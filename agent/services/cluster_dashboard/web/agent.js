"use strict";

(() => {
  const PRESETS = {
    video_only: "为 UE1 开通边缘视频处理业务，引导至边缘节点处理并交付，下行保障 5 Mbps。",
    transfer_only: "为 UE2 开通核心网大传输业务，下行带宽限制在 4 Mbps 以内。",
    dual: "为 UE1 开通边缘视频处理业务，要求下行带宽不低于 5 Mbps；\n同时为 UE2 开通核心网大传输业务，下行带宽限制在 4 Mbps 以内。",
    overbudget:
      "为 UE1 开通边缘视频处理业务要求下行不低于 7 Mbps；\n同时为 UE2 开通核心网大传输业务要求下行不低于 5 Mbps。",
  };

  const LANE_IDS = ["agent", "k8s", "steer", "pcf_smf", "upf"];
  const LANE_LABELS = {
    agent: "Agent 编排器",
    k8s: "K8s API",
    steer: "引导网关",
    pcf_smf: "PCF / SMF",
    upf: "OAI UPF",
  };
  const LANE_X = { agent: 50, k8s: 150, steer: 250, pcf_smf: 350, upf: 450 };

  let backend = null;
  let k8sState = null;
  let currentMode = "live";
  let currentProvider = "deepseek";
  let currentJob = null;
  let sessionTurns = [];
  let uploadedVideo = null;
  let pollTimer = null;
  let tickTimer = null;
  let pollFailCount = 0;
  let modalShownForJobId = null;
  let selectedStepId = "cf-decision";
  const openStages = new Set();

  function showAlert(msg = "") {
    const el = $("#agent-alert");
    if (!el) return;
    el.textContent = msg;
    el.hidden = !msg;
  }

  function showK8sNote(msg = "") {
    const el = $("#agent-k8s-note");
    if (!el) return;
    el.textContent = msg;
    el.hidden = !msg;
  }

  async function api(path, body, method) {
    const opts = { headers: {} };
    if (body !== undefined) {
      opts.method = method || "POST";
      opts.headers["Content-Type"] = "application/json";
      if (backend?.token) opts.headers["X-Agent-Token"] = backend.token;
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(path, opts);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.error || `请求失败（${resp.status}）`);
    return data;
  }

  function defaultStages() {
    return [
      { id: "decision", index: 1, title: "① 编排决策", status: "idle", summary: "待输入量化需求（含环境感知与首轮方案生成）", elapsedMs: null, details: [] },
      { id: "validate", index: 2, title: "② 下发前校验", status: "idle", summary: "待执行 6 项确定性约束校验", elapsedMs: null, details: [] },
      { id: "dispatch", index: 3, title: "③ 下发", status: "idle", summary: "待展开 DAG 波次并向 K8s 提交目标状态", elapsedMs: null, details: [] },
      { id: "container", index: 4, title: "④ 拉镜像或复用", status: "idle", summary: "待判定 0→1 冷启动拉起或热实例复用", elapsedMs: null, details: [] },
      { id: "policy", index: 5, title: "⑤ 策略调整", status: "idle", summary: "待写入引导转发路由与 UPF 原生带宽队列", elapsedMs: null, details: [] },
      { id: "effective", index: 6, title: "⑥ 配置生效", status: "idle", summary: "待集群只读核验生效（到达 T_end 停表）", elapsedMs: null, details: [] },
    ];
  }

  function defaultCallFlowSteps(stages) {
    const map = Object.fromEntries((stages || defaultStages()).map((s) => [s.id, s]));
    return [
      { id: "cf-decision", stageIndex: "①", stageId: "decision", from: "agent", to: "agent", kind: "self", protocol: "Perception + LLM/Rule", title: "编排决策（感知 + 首轮方案生成）", subtitle: map.decision?.summary, elapsedMs: map.decision?.elapsedMs, status: map.decision?.status || "idle", evidence: { title: "① 编排决策证据", badge: fmtMs(map.decision?.elapsedMs), rows: ["等待提交量化业务需求起表（T_start）"], details: map.decision?.details || [] } },
      { id: "cf-validate", stageIndex: "②", stageId: "validate", from: "agent", to: "agent", kind: "self", protocol: "Deterministic Gate (6 Rules)", title: "下发前确定性安全校验", subtitle: map.validate?.summary, elapsedMs: map.validate?.elapsedMs, status: map.validate?.status || "idle", evidence: { title: "② 下发前校验回执", badge: fmtMs(map.validate?.elapsedMs), rows: ["核验引用绑定、新鲜度、来源、完整性、目录依赖与 10M 共享预算"], details: map.validate?.details || [] } },
      { id: "cf-dispatch", stageIndex: "③", stageId: "dispatch", from: "agent", to: "k8s", kind: "call", protocol: "DAG + AppsV1 PATCH", title: "编排指令转译与下发", subtitle: map.dispatch?.summary, elapsedMs: map.dispatch?.elapsedMs, status: map.dispatch?.status || "idle", evidence: { title: "③ 下发指令证据", badge: fmtMs(map.dispatch?.elapsedMs), rows: ["展开拓扑波次并向 K8s 控制面提交 Deployment 目标状态"], details: map.dispatch?.details || [] } },
      { id: "cf-container", stageIndex: "④", stageId: "container", from: "k8s", to: "agent", kind: "return", protocol: "Pod Readiness (0→1 / 1/1)", title: "拉镜像或复用", subtitle: map.container?.summary, elapsedMs: map.container?.elapsedMs, status: map.container?.status || "idle", evidence: { title: "④ 容器拉起或复用证据", badge: fmtMs(map.container?.elapsedMs), rows: ["区分第一次 0 副本冷启动拉起与第二次热实例直接复用"], details: map.container?.details || [] } },
      { id: "cf-policy", stageIndex: "⑤", stageId: "policy", from: "agent", to: "upf", via: ["steer", "pcf_smf"], kind: "call", protocol: "Route + N5/N4 PFCP", title: "业务路由与原生 QoS 策略调整", subtitle: map.policy?.summary, elapsedMs: map.policy?.elapsedMs, status: map.policy?.status || "idle", evidence: { title: "⑤ 策略调整证据", badge: fmtMs(map.policy?.elapsedMs), rows: ["写入引导网关路由及 PCF → SMF → PFCP → OAI UPF 带宽队列"], details: map.policy?.details || [] } },
      { id: "cf-effective", stageIndex: "⑥", stageId: "effective", from: "upf", to: "agent", via: ["k8s", "steer"], kind: "return", protocol: "Read-only HTB Verify", title: "配置集群生效核验（T_end 停表）", subtitle: map.effective?.summary, elapsedMs: map.effective?.elapsedMs, status: map.effective?.status || "idle", evidence: { title: "⑥ 配置生效核验证据", badge: fmtMs(map.effective?.elapsedMs), rows: ["只读确认容器 Ready、路由激活且 UPF 策略 installed 即停表"], details: map.effective?.details || [] } },
    ];
  }

  function fmtMs(ms) {
    return ms == null ? "—" : `${(ms / 1000).toFixed(2)} s`;
  }

  function stageDotClass(status) {
    if (status === "running") return "agent-dot busy";
    if (status === "done") return "agent-dot ok";
    if (status === "fail") return "agent-dot err";
    return "agent-dot";
  }

  function startupBadgeClass(mode) {
    if (mode === "cold_start") return "agent-badge cold";
    if (mode === "reuse") return "agent-badge reuse";
    return "agent-badge neutral";
  }

  function upsertTurn(job) {
    if (!job || !job.id) return;
    const idx = sessionTurns.findIndex((t) => t.id === job.id);
    if (idx >= 0) sessionTurns[idx] = job;
    else sessionTurns.push(job);
  }

  function updateHeaderPills() {
    if (!backend) return;
    const modelPill = $("#agent-model-pill");
    if (modelPill) {
      modelPill.innerHTML = `<span class="agent-dot ${backend.configured ? "ok" : "err"}"></span>${backend.configured ? "DeepSeek 就绪" : "未配置密钥"}`;
    }
    const busy = Boolean(backend.clusterBusy || (currentJob && currentJob.status === "running" && currentJob.mode === "live"));
    const clusterPill = $("#agent-cluster-pill");
    if (clusterPill) {
      clusterPill.innerHTML = `<span class="agent-dot ${busy ? "busy" : "ok"}"></span>${busy ? "集群操作中" : "集群空闲"}`;
    }

    const k8sPill = $("#agent-k8s-pill");
    if (k8sPill) {
      if (k8sState && k8sState.available) {
        const fns = Object.values(k8sState.functions || {});
        const readyCnt = fns.filter((f) => f.ready).length;
        k8sPill.innerHTML = `<span class="agent-dot ${readyCnt > 0 ? "ok" : ""}"></span>动态容器：${readyCnt}/${fns.length || 3} 运行中`;
      } else {
        k8sPill.innerHTML = `<span class="agent-dot"></span>动态容器：待查询`;
      }
    }

    const upfPill = $("#agent-upf-pill");
    if (upfPill) {
      const res = backend.resident || {};
      const comm = Number(res.committedMbps || 0).toFixed(1);
      const lim = Number(res.limitMbps || 10).toFixed(1);
      upfPill.innerHTML = `<span class="agent-dot ${Number(comm) > 0 ? "busy" : "ok"}"></span>UPF 预留：${comm} / ${lim}M`;
    }

    const running = Boolean(currentJob && currentJob.status === "running");
    const runBtn = $("#agent-run-btn");
    if (runBtn) runBtn.disabled = running;
    const globalResetBtn = $("#agent-global-reset-btn");
    if (globalResetBtn) globalResetBtn.disabled = running || !backend.enabled;
  }

  // ---- 左栏：连续编排会话流渲染 ----
  function renderChatStream() {
    const host = $("#agent-chat-stream");
    const cntEl = $("#agent-turn-count");
    if (cntEl) cntEl.textContent = `${sessionTurns.length} 轮`;
    if (!host) return;

    if (!sessionTurns.length) {
      host.innerHTML = `<div class="agent-chat-empty">
        <strong>连续编排会话已就绪</strong><br />
        1. 发送量化业务需求后立即从 <code>T_start</code> 开始记时，集群核验配置生效即在 <code>T_end</code> 停表（测速与视频传输不计入编排耗时）。<br />
        2. 首次从 0 副本拉起容器记为<strong>冷启动</strong>；跑完选择<strong>【保留运行态】</strong>后继续发送下一轮请求，即可直接实测<strong>第二次实例复用</strong>、跨 UE 业务叠加或在线带宽调整。
      </div>`;
      return;
    }

    host.innerHTML = sessionTurns
      .map((turn, i) => {
        const isSel = currentJob && currentJob.id === turn.id;
        const msgText = (turn.messages || []).join("；");
        const stMode = turn.startupMode;
        const stLabel = turn.startupLabel || turn.modeLabel || "编排";
        const orchText = turn.orchestrationText || turn.elapsedText || "计时中…";
        const statusBadge =
          turn.status === "running"
            ? `<span class="agent-badge neutral">执行中</span>`
            : turn.passed
              ? `<span class="agent-badge ok">生效通过</span>`
              : turn.status === "blocked"
                ? `<span class="agent-badge err">校验拦截</span>`
                : `<span class="agent-badge err">执行异常</span>`;

        const replanHtml =
          turn.replan && turn.replan.triggered
            ? `<div class="agent-turn-replan">↳ 局部重规划（独立单列）：${esc(fmtMs(turn.replan.elapsedMs))}（${esc(turn.replan.rounds)} 轮）</div>`
            : "";

        const postItems = turn.postVerification?.items || [];
        const postHtml = postItems.length
          ? `<div class="agent-turn-post">附加验证（不计入编排）：${esc(postItems.join(" ｜ "))}</div>`
          : "";

        let actionHtml = "";
        if (turn.status !== "running") {
          const btns = [];
          if (turn.mode === "live" && turn.retentionState === "pending_choice") {
            btns.push(`<button type="button" class="agent-small-button primary-mini" data-turn-lifecycle="retain" data-job-id="${esc(turn.id)}">保留运行态</button>`);
            btns.push(`<button type="button" class="agent-small-button danger" data-turn-lifecycle="reset" data-job-id="${esc(turn.id)}">有序撤场归零</button>`);
          } else if (turn.mode === "live" && turn.retentionState === "retained") {
            btns.push(`<span class="agent-retention-tag retained">✓ 已保留运行态（容器与策略驻留）</span>`);
            btns.push(`<button type="button" class="agent-small-button danger" data-turn-lifecycle="reset" data-job-id="${esc(turn.id)}">撤场归零</button>`);
          } else if (turn.mode === "live" && turn.retentionState === "reset") {
            btns.push(`<span class="agent-retention-tag reset">已撤场归零（0 副本基线）</span>`);
          }
          btns.push(`<button type="button" class="agent-small-button" data-turn-export="${esc(turn.id)}">导出 JSON</button>`);
          if (!turn.saved) {
            btns.push(`<button type="button" class="agent-small-button" data-turn-save="${esc(turn.id)}">保存</button>`);
          }
          actionHtml = `<div class="agent-turn-actions">${btns.join("")}</div>`;
        }

        return `<div class="agent-turn ${isSel ? "selected" : ""}" data-select-turn="${esc(turn.id)}">
          <div class="agent-turn-user">
            <span class="agent-turn-idx">第 ${esc(turn.turnIndex || i + 1)} 轮</span>
            <div class="agent-turn-msg">${esc(msgText)}</div>
          </div>
          <div class="agent-turn-reply">
            <div class="agent-turn-meta">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                ${statusBadge}
                <span class="${startupBadgeClass(stMode)}">${esc(stLabel)}</span>
              </div>
              <span class="agent-turn-total">编排合计：${esc(orchText)}</span>
            </div>
            ${replanHtml}
            ${postHtml}
            ${actionHtml}
          </div>
        </div>`;
      })
      .join("");
  }

  // ---- 右栏顶部：自动识别会话内「第一次冷启动 vs 第二次复用」并渲染对比条 ----
  function renderCompareBar() {
    const bar = $("#agent-compare-bar");
    if (!bar) return;
    const colds = sessionTurns.filter((t) => t.passed && t.startupMode === "cold_start" && finite(t.orchestrationMs));
    const reuses = sessionTurns.filter((t) => t.passed && t.startupMode === "reuse" && finite(t.orchestrationMs));
    if (!colds.length || !reuses.length) {
      bar.hidden = true;
      return;
    }
    const c = colds[colds.length - 1];
    const r = reuses[reuses.length - 1];
    const cStage4 = (c.stages || []).find((s) => s.id === "container")?.elapsedMs ?? 0;
    const rStage4 = (r.stages || []).find((s) => s.id === "container")?.elapsedMs ?? 0;
    const savedMs = c.orchestrationMs - r.orchestrationMs;
    const savedPct = c.orchestrationMs > 0 ? ((savedMs / c.orchestrationMs) * 100).toFixed(1) : "0.0";

    bar.innerHTML = `<div><strong>冷启动 vs 第二次复用实测对照</strong> <span class="agent-muted">（第 ${esc(c.turnIndex)} 轮 vs 第 ${esc(r.turnIndex)} 轮）</span></div>
      <div class="agent-compare-metrics">
        <span>④ 拉镜像/复用：<strong>${esc(fmtMs(cStage4))} → ${esc(fmtMs(rStage4))}</strong></span>
        <span>编排合计：<strong>${esc(fmtMs(c.orchestrationMs))} → ${esc(fmtMs(r.orchestrationMs))}</strong>（${savedMs >= 0 ? `缩短 ${esc(savedPct)}%` : "策略增量变更"}）</span>
      </div>`;
    bar.hidden = false;
  }

  // ---- 右栏核心：3GPP 5 列网元信令交互时序图 SVG 渲染 ----
  function drawRowSvg(step) {
    const lifelines = LANE_IDS.map(
      (id) => `<line x1="${LANE_X[id]}" y1="0" x2="${LANE_X[id]}" y2="46" stroke="#d9e2ec" stroke-width="1.2" stroke-dasharray="3,3" />`,
    ).join("");

    const color =
      step.status === "fail"
        ? "#db5d64"
        : step.kind === "replan"
          ? "#d97706"
          : step.status === "running"
            ? "#d97706"
            : step.status === "done"
              ? "#0f766e"
              : "#94a3b8";

    const x1 = LANE_X[step.from] || 50;
    const x2 = LANE_X[step.to] || 50;

    if (x1 === x2) {
      const fill = step.kind === "replan" ? "#fffbeb" : step.status === "done" ? "#f0fdfa" : "#f8fafc";
      return `<svg viewBox="0 0 500 46" preserveAspectRatio="none" aria-hidden="true">
        ${lifelines}
        <rect x="${x1 - 42}" y="10" width="175" height="26" rx="6" fill="${fill}" stroke="${color}" stroke-width="1.5" />
        <text x="${x1 + 45}" y="26" text-anchor="middle" fill="${color}" font-size="11" font-weight="600" font-family="ui-monospace, Consolas, monospace">${esc(step.protocol || "")}</text>
      </svg>`;
    }

    const goRight = x2 > x1;
    const endX = goRight ? x2 - 6 : x2 + 6;
    const arrowPts = goRight
      ? `${x2},26 ${x2 - 8},21.5 ${x2 - 8},30.5`
      : `${x2},26 ${x2 + 8},21.5 ${x2 + 8},30.5`;
    const dash = step.kind === "return" ? 'stroke-dasharray="5,3"' : "";
    const midX = (x1 + x2) / 2;

    const viaDots = (step.via || [])
      .map((vid) => {
        const vx = LANE_X[vid];
        return vx ? `<circle cx="${vx}" cy="26" r="3.5" fill="#ffffff" stroke="${color}" stroke-width="1.6" />` : "";
      })
      .join("");

    return `<svg viewBox="0 0 500 46" preserveAspectRatio="none" aria-hidden="true">
      ${lifelines}
      <circle cx="${x1}" cy="26" r="3.5" fill="${color}" />
      <line x1="${x1}" y1="26" x2="${endX}" y2="26" stroke="${color}" stroke-width="1.9" ${dash} />
      <polygon points="${arrowPts}" fill="${color}" />
      ${viaDots}
      <text x="${midX}" y="16" text-anchor="middle" fill="${color}" font-size="10.8" font-weight="600" font-family="ui-monospace, Consolas, monospace">${esc(step.protocol || "")}</text>
    </svg>`;
  }

  function getCallFlowSteps(job) {
    if (job?.callFlow?.steps?.length) return job.callFlow.steps;
    return defaultCallFlowSteps(job?.stages);
  }

  function renderCallFlow(job) {
    const host = $("#agent-callflow");
    if (!host) return;
    const steps = getCallFlowSteps(job);
    const maxMs = Math.max(1, ...steps.map((s) => Number(s.elapsedMs || 0)));
    if (!steps.some((s) => s.id === selectedStepId)) {
      selectedStepId = steps[0]?.id || "cf-decision";
    }

    const lanesHtml = LANE_IDS.map((id) => `<div><span class="cf-lane-box">${esc(LANE_LABELS[id])}</span></div>`).join("");

    const rowsHtml = steps
      .map((st) => {
        const pctWidth = st.elapsedMs != null && st.elapsedMs > 0 ? Math.max(4, Math.min(100, (st.elapsedMs / maxMs) * 100)) : 0;
        const active = st.id === selectedStepId;
        const cls = [
          "cf-row",
          active ? "active" : "",
          st.kind === "replan" ? "is-replan" : "",
          st.status === "skip" ? "is-skip" : "",
        ]
          .filter(Boolean)
          .join(" ");

        return `<div class="${cls}" data-cf-step="${esc(st.id)}">
          <div class="cf-meta">
            <div class="cf-meta-top">
              <span class="cf-stage-name"><span class="${stageDotClass(st.status)}"></span>${esc(st.stageIndex)} ${esc(st.title.split("（")[0])}</span>
              <span class="cf-stage-dur">${esc(fmtMs(st.elapsedMs))}</span>
            </div>
            <div class="cf-bar-track"><div class="cf-bar-fill" style="width:${pctWidth.toFixed(1)}%"></div></div>
            <div class="cf-sub" title="${esc(st.subtitle || "")}">${esc(st.subtitle || "待运行")}</div>
          </div>
          <div class="cf-diagram">${drawRowSvg(st)}</div>
        </div>`;
      })
      .join("");

    let stopBanner = `<div class="cf-stop-banner pending"><span>⏱ 编排计时终点（T_end）：等待配置在集群核验生效后停表</span><span>—</span></div>`;
    if (job) {
      if (job.orchestrationLocked && job.passed !== false) {
        stopBanner = `<div class="cf-stop-banner">
          <span>🏁 T_end 编排计时已停表（全部配置已在集群核验生效 · ${esc(job.startupLabel || job.modeLabel)}）</span>
          <span>编排合计：${esc(job.orchestrationText || fmtMs(job.orchestrationMs))}</span>
        </div>`;
      } else if (job.status === "blocked" || job.status === "failed") {
        stopBanner = `<div class="cf-stop-banner failed">
          <span>✕ 编排未达生效终点（${esc(job.status === "blocked" ? "安全校验拦截，集群零变更" : "执行异常中断")}）</span>
          <span>耗时：${esc(job.orchestrationText || job.elapsedText || "—")}</span>
        </div>`;
      }
    }

    host.innerHTML = `<div class="cf-grid">
      <div class="cf-header">
        <div>六段计时分解（T_start → T_end）</div>
        <div class="cf-lanes-head">${lanesHtml}</div>
      </div>
      ${rowsHtml}
      ${stopBanner}
    </div>`;

    renderInspector(steps.find((s) => s.id === selectedStepId) || steps[0]);
    renderPostBox(job);
  }

  function renderPostBox(job) {
    const box = $("#agent-post-box");
    if (!box) return;
    const pv = job?.postVerification;
    if (!pv || (!pv.enabled && !(pv.items && pv.items.length))) {
      box.hidden = true;
      return;
    }
    const statusText = pv.status === "running" ? "正在执行业务发流验证（编排秒表已锁定）…" : "已完成（以下耗时严格排除在编排计时之外）";
    const extraDur = [];
    if (pv.iperfMs > 0) extraDur.push(`测速 ${fmtMs(pv.iperfMs)}`);
    if (pv.videoMs > 0) extraDur.push(`视频闭环 ${fmtMs(pv.videoMs)}`);
    const itemsHtml = (pv.items || []).length
      ? `<ul class="agent-post-list">${pv.items.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>`
      : `<div class="agent-muted">等待业务流核验返回…</div>`;

    box.innerHTML = `<div class="agent-post-head">
        <span>编排停表（T_end）后附加业务验证 · ${esc(statusText)}</span>
        <span class="agent-mono">${esc(extraDur.join(" · "))}</span>
      </div>
      ${itemsHtml}`;
    box.hidden = false;
  }

  function renderInspector(step) {
    const host = $("#agent-inspector");
    if (!host || !step) return;
    const ev = step.evidence || { title: step.title, badge: fmtMs(step.elapsedMs), rows: [], details: [] };
    const rowsHtml = (ev.rows || []).length
      ? `<div class="agent-inspector-rows">${ev.rows.map((r) => `<div>${esc(r)}</div>`).join("")}</div>`
      : "";
    const detailBoxes = (ev.details || [])
      .slice(0, 2)
      .map(
        (g) =>
          `<div class="agent-detail-box"><h3>${esc(g.group)}</h3><ul>${(g.items || [])
            .map((line) => `<li>${esc(line)}</li>`)
            .join("")}</ul></div>`,
      )
      .join("");

    host.innerHTML = `<div class="agent-inspector-head">
        <strong>证据透视 · ${esc(ev.title || step.title)}</strong>
        <span class="agent-badge neutral">${esc(ev.badge || fmtMs(step.elapsedMs))}</span>
      </div>
      ${rowsHtml}
      ${detailBoxes ? `<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:8px;">${detailBoxes}</div>` : ""}`;
  }

  // ---- 右栏下方：六段分项核验明细折叠表 ----
  function renderStages(stages) {
    const host = $("#agent-stages");
    if (!host) return;
    const list = stages && stages.length ? stages : defaultStages();
    host.innerHTML = list
      .map((st) => {
        const isOpen = openStages.has(st.id);
        const detailHtml =
          st.details && st.details.length
            ? st.details
                .map(
                  (g) =>
                    `<div class="agent-detail-box"><h3>${esc(g.group)}</h3><ul>${(g.items || [])
                      .map((line) => `<li>${esc(line)}</li>`)
                      .join("")}</ul></div>`,
                )
                .join("")
            : `<p class="agent-muted">暂无详细数据</p>`;
        return `<div class="agent-stage ${isOpen ? "open" : ""} ${st.status === "skip" ? "is-skip" : ""}" data-stage-id="${esc(st.id)}">
          <button type="button" class="agent-stage-head" data-stage-toggle="${esc(st.id)}">
            <div class="agent-stage-left">
              <span class="${stageDotClass(st.status)}"></span>
              <span class="agent-stage-title">${esc(st.title)}</span>
              <span class="agent-stage-sum">${esc(st.summary || "待运行")}</span>
            </div>
            <div class="agent-stage-right">
              <span class="agent-stage-time">${esc(fmtMs(st.elapsedMs))}</span>
              <span class="agent-stage-arrow">▼</span>
            </div>
          </button>
          <div class="agent-stage-panel" ${isOpen ? "" : "hidden"}>${detailHtml}</div>
        </div>`;
      })
      .join("");
  }

  function renderSavedList(saved) {
    const list = saved || [];
    const cnt = $("#agent-saved-count");
    if (cnt) cnt.textContent = `${list.length} 条`;
    const host = $("#agent-saved-list");
    if (!host) return;
    if (!list.length) {
      host.innerHTML = `<p class="agent-muted">暂无已保存记录</p>`;
      return;
    }
    host.innerHTML = list
      .map((rec) => {
        const ok = rec.passed === true;
        const stTag = rec.startupLabel ? ` · ${rec.startupLabel}` : "";
        return `<button type="button" class="agent-saved-item" data-saved-id="${esc(rec.id)}">
          <div>
            <div class="agent-saved-title">${esc(rec.title || rec.modeLabel || "编排记录")}</div>
            <div class="agent-saved-meta">${esc(rec.elapsedText || "—")}${esc(stTag)} · ${esc((rec.savedAt || rec.createdAt || "").slice(5, 16).replace("T", " "))}</div>
          </div>
          <span class="agent-badge ${ok ? "ok" : "err"}">${ok ? "达标" : "拦截"}</span>
        </button>`;
      })
      .join("");
  }

  function syncJobToUI(job, isLivePoll = false) {
    currentJob = job;
    if (job) upsertTurn(job);
    const elBadge = $("#agent-startup-badge");
    const elElapsed = $("#agent-elapsed");

    if (!job) {
      if (elBadge) elBadge.hidden = true;
      if (elElapsed) {
        elElapsed.textContent = "编排合计：—";
        elElapsed.classList.remove("locked");
      }
      renderChatStream();
      renderCompareBar();
      renderCallFlow(null);
      renderStages(defaultStages());
      updateHeaderPills();
      return;
    }

    if (elBadge) {
      elBadge.hidden = false;
      elBadge.className = startupBadgeClass(job.startupMode);
      elBadge.textContent = job.startupLabel || job.modeLabel || "编排";
    }

    if (elElapsed) {
      if (job.orchestrationLocked && job.orchestrationText) {
        elElapsed.textContent = `编排合计：${job.orchestrationText}`;
        elElapsed.classList.toggle("locked", job.passed !== false);
      } else if (job.status === "running" && job.createdAt) {
        const sec = Math.max(0, (Date.now() - Date.parse(job.createdAt)) / 1000);
        elElapsed.textContent = `编排计时中：${sec.toFixed(1)} s`;
        elElapsed.classList.remove("locked");
      } else {
        elElapsed.textContent = `编排合计：${job.orchestrationText || job.elapsedText || "—"}`;
        elElapsed.classList.remove("locked");
      }
    }

    (job.stages || []).forEach((st) => {
      if (st.status === "fail") openStages.add(st.id);
    });

    renderChatStream();
    renderCompareBar();
    renderCallFlow(job);
    renderStages(job.stages);
    updateHeaderPills();

    if (isLivePoll && job.status !== "running" && modalShownForJobId !== job.id) {
      modalShownForJobId = job.id;
      openFinishDialog(job);
      refreshK8s();
    }
  }

  function openFinishDialog(job) {
    const dlg = $("#agent-finish-dialog");
    if (!dlg) return;
    const ok = job.passed === true;
    const badge = $("#agent-modal-badge");
    badge.textContent = ok ? (job.startupLabel || "已通过") : job.status === "blocked" ? "已拦截" : "执行异常";
    badge.className = `agent-badge ${ok ? "ok" : "err"}`;
    $("#agent-modal-title").textContent = ok
      ? `编排与核验完成（${job.orchestrationText || job.elapsedText}）`
      : job.status === "blocked"
        ? "方案未通过安全校验"
        : "编排执行中断";

    const stageLines = (job.stages || [])
      .filter((s) => s.elapsedMs != null)
      .map((s) => `${s.title}：${fmtMs(s.elapsedMs)}`);
    const lines = [
      ...(job.summaryLines || []),
      ...(stageLines.length ? [`六段明细：${stageLines.join(" ｜ ")}`] : []),
    ];
    $("#agent-modal-summary").innerHTML = (lines.length ? lines : [job.error || "可导出完整 JSON 报告查看细节。"])
      .map((l) => `<div>• ${esc(l)}</div>`)
      .join("");

    const lcBox = $("#agent-modal-lifecycle");
    if (lcBox) {
      lcBox.hidden = !(job.mode === "live" && job.retentionState === "pending_choice");
    }

    $("#agent-modal-save").disabled = Boolean(job.saved);
    $("#agent-modal-save").textContent = job.saved ? "已保存" : "保存记录";
    if (!dlg.open) dlg.showModal();
  }

  async function refreshState() {
    try {
      backend = await api("/api/agent/state");
      if (Array.isArray(backend.turns) && backend.turns.length) {
        sessionTurns = backend.turns;
      }
      renderSavedList(backend.saved);
      if (backend.activeJob && backend.activeJob.status === "running") {
        syncJobToUI(backend.activeJob, false);
        startPolling(backend.activeJob.id);
      } else if (sessionTurns.length && !currentJob) {
        syncJobToUI(sessionTurns[sessionTurns.length - 1], false);
      } else if (backend.activeJob && !currentJob) {
        syncJobToUI(backend.activeJob, false);
      } else {
        renderChatStream();
        renderCompareBar();
        updateHeaderPills();
      }
    } catch (err) {
      showAlert(err.message);
    }
  }

  async function refreshK8s() {
    try {
      k8sState = await api("/api/agent/k8s");
      updateHeaderPills();
    } catch (_err) {
      k8sState = { available: false };
      updateHeaderPills();
    }
  }

  function stopPolling() {
    if (pollTimer) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
    if (tickTimer) {
      clearInterval(tickTimer);
      tickTimer = null;
    }
    pollFailCount = 0;
  }

  function startPolling(jobId) {
    stopPolling();
    tickTimer = setInterval(() => {
      if (
        currentJob &&
        currentJob.id === jobId &&
        currentJob.status === "running" &&
        !currentJob.orchestrationLocked &&
        currentJob.createdAt
      ) {
        const sec = Math.max(0, (Date.now() - Date.parse(currentJob.createdAt)) / 1000);
        const el = $("#agent-elapsed");
        if (el) el.textContent = `编排计时中：${sec.toFixed(1)} s`;
      }
    }, 250);

    async function pollOnce() {
      try {
        const job = await api(`/api/agent/jobs/${jobId}`);
        pollFailCount = 0;
        syncJobToUI(job, true);
        if (job.status !== "running") {
          stopPolling();
          refreshState();
          return;
        }
        pollTimer = setTimeout(pollOnce, 900);
      } catch (err) {
        pollFailCount += 1;
        if (pollFailCount >= 12) {
          stopPolling();
          showAlert(`状态轮询中断（${err.message}），请刷新页面查看最终结果。`);
          $("#agent-run-btn").disabled = false;
          return;
        }
        pollTimer = setTimeout(pollOnce, 1400);
      }
    }
    pollTimer = setTimeout(pollOnce, 700);
  }

  async function handleLifecycle(action, jobId) {
    showAlert("");
    if (action === "reset") {
      showK8sNote("正在执行有序撤场归零（逆序撤回 UPF 策略并将动态功能容器缩回 0 副本休眠态）…");
    }
    const dlg = $("#agent-finish-dialog");
    if (dlg?.open) dlg.close();
    try {
      const res = await api("/api/agent/lifecycle", { action, ...(jobId ? { jobId } : {}) }, "POST");
      if (res.resident && backend) backend.resident = res.resident;
      if (res.k8s) k8sState = res.k8s;
      if (res.job) {
        upsertTurn(res.job);
        if (currentJob && currentJob.id === res.job.id) currentJob = res.job;
      }
      if (action === "clear_session") {
        sessionTurns = [];
        syncJobToUI(null, false);
      } else {
        await refreshState();
        await refreshK8s();
        if (currentJob) syncJobToUI(sessionTurns.find((t) => t.id === currentJob.id) || currentJob, false);
      }
      showK8sNote(res.message || "运行态操作已完成");
    } catch (err) {
      showK8sNote("");
      showAlert(err.message);
    }
  }

  // ========= 事件绑定 =========
  $$("[data-agent-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      currentMode = btn.dataset.agentMode;
      $$("[data-agent-mode]").forEach((b) => b.classList.toggle("active", b === btn));
      const opts = $("#agent-live-opts");
      if (opts) opts.hidden = currentMode !== "live";
    });
  });

  $$("[data-agent-provider]").forEach((btn) => {
    btn.addEventListener("click", () => {
      currentProvider = btn.dataset.agentProvider;
      $("#agent-engine-label").textContent = currentProvider === "deepseek" ? "DeepSeek" : "规则基线";
      $("#agent-engine-menu").removeAttribute("open");
    });
  });

  $$("[data-agent-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("#agent-input").value = PRESETS[btn.dataset.agentPreset] || "";
      showAlert("");
    });
  });

  $("#agent-opt-video")?.addEventListener("change", (e) => {
    const box = $("#agent-video-src-box");
    if (box) box.hidden = !e.target.checked;
  });

  $$('input[name="agent-video-src"]').forEach((radio) => {
    radio.addEventListener("change", (e) => {
      $("#agent-upload-row").hidden = e.target.value !== "upload";
    });
  });

  $("#agent-video-file")?.addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    showAlert("");
    $("#agent-video-name").textContent = `上传中：${file.name}`;
    try {
      const resp = await fetch("/api/agent/upload-video", {
        method: "POST",
        headers: {
          "Content-Type": "application/octet-stream",
          "X-Agent-Token": backend?.token || "",
          "X-Filename": encodeURIComponent(file.name),
        },
        body: file,
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.error || "上传失败");
      uploadedVideo = data;
      $("#agent-video-name").textContent = `${data.filename} (${(data.sizeBytes / 1024 / 1024).toFixed(2)} MB)`;
    } catch (err) {
      uploadedVideo = null;
      $("#agent-video-name").textContent = "上传失败";
      showAlert(err.message);
    }
  });

  $("#agent-callflow")?.addEventListener("click", (e) => {
    const row = e.target.closest("[data-cf-step]");
    if (!row) return;
    selectedStepId = row.dataset.cfStep;
    renderCallFlow(currentJob);
  });

  $("#agent-stages")?.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-stage-toggle]");
    if (!btn) return;
    const id = btn.dataset.stageToggle;
    if (openStages.has(id)) openStages.delete(id);
    else openStages.add(id);
    renderStages(currentJob?.stages);
  });

  let allOpen = false;
  $("#agent-toggle-all")?.addEventListener("click", () => {
    allOpen = !allOpen;
    openStages.clear();
    if (allOpen) ["decision", "validate", "dispatch", "container", "policy", "effective"].forEach((id) => openStages.add(id));
    renderStages(currentJob?.stages);
  });

  $("#agent-chat-stream")?.addEventListener("click", async (e) => {
    const lcBtn = e.target.closest("[data-turn-lifecycle]");
    if (lcBtn) {
      e.stopPropagation();
      await handleLifecycle(lcBtn.dataset.turnLifecycle, lcBtn.dataset.jobId);
      return;
    }
    const expBtn = e.target.closest("[data-turn-export]");
    if (expBtn) {
      e.stopPropagation();
      window.location.href = `/api/agent/jobs/${expBtn.dataset.turnExport}/report`;
      return;
    }
    const saveBtn = e.target.closest("[data-turn-save]");
    if (saveBtn) {
      e.stopPropagation();
      try {
        await api(`/api/agent/jobs/${saveBtn.dataset.turnSave}/save`, {}, "POST");
        await refreshState();
      } catch (err) {
        showAlert(err.message);
      }
      return;
    }
    const card = e.target.closest("[data-select-turn]");
    if (card) {
      const found = sessionTurns.find((t) => t.id === card.dataset.selectTurn);
      if (found) syncJobToUI(found, false);
    }
  });

  $("#agent-saved-list")?.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-saved-id]");
    if (!btn) return;
    try {
      const job = await api(`/api/agent/jobs/${btn.dataset.savedId}`);
      openStages.clear();
      openStages.add("decision");
      syncJobToUI(job, false);
    } catch (err) {
      showAlert(err.message);
    }
  });

  $("#agent-run-btn")?.addEventListener("click", async () => {
    showAlert("");
    showK8sNote("");
    const lines = $("#agent-input")
      .value.split(/\n+/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (!lines.length) {
      showAlert("请输入至少一条量化业务需求。");
      return;
    }
    const videoSource = $('input[name="agent-video-src"]:checked')?.value || "builtin";
    const includeVideo = Boolean($("#agent-opt-video")?.checked);
    const payload = {
      messages: lines,
      mode: currentMode,
      provider: currentProvider,
      measureSeconds: currentMode === "live" && $("#agent-opt-iperf")?.checked ? 8 : 0,
      includeVideo: currentMode === "live" && includeVideo,
      videoSource,
      ...(currentMode === "live" && includeVideo && videoSource === "upload" && uploadedVideo
        ? { videoUploadId: uploadedVideo.uploadId }
        : {}),
    };
    try {
      openStages.clear();
      selectedStepId = "cf-decision";
      modalShownForJobId = null;
      const job = await api("/api/agent/run", payload, "POST");
      syncJobToUI(job, false);
      startPolling(job.id);
    } catch (err) {
      showAlert(err.message);
    }
  });

  $("#agent-reset-btn")?.addEventListener("click", () => handleLifecycle("clear_session"));
  $("#agent-global-reset-btn")?.addEventListener("click", () => handleLifecycle("reset", currentJob?.id));
  $("#agent-modal-retain")?.addEventListener("click", () => handleLifecycle("retain", currentJob?.id));
  $("#agent-modal-reset")?.addEventListener("click", () => handleLifecycle("reset", currentJob?.id));

  $("#agent-k8s-toggle")?.addEventListener("click", async () => {
    showAlert("");
    showK8sNote("正在切换边缘视频容器状态，请稍候…");
    $("#agent-k8s-toggle").disabled = true;
    try {
      const res = await api("/api/agent/k8s/action", { action: "toggle_video" }, "POST");
      if (res.k8s) k8sState = res.k8s;
      updateHeaderPills();
      showK8sNote(res.message || "操作已完成");
    } catch (err) {
      showK8sNote("");
      showAlert(err.message);
    } finally {
      $("#agent-k8s-toggle").disabled = false;
    }
  });

  $("#agent-modal-close")?.addEventListener("click", () => $("#agent-finish-dialog").close());
  $("#agent-modal-export")?.addEventListener("click", () => {
    if (!currentJob) return;
    window.location.href = `/api/agent/jobs/${currentJob.id}/report`;
  });
  $("#agent-modal-save")?.addEventListener("click", async () => {
    if (!currentJob) return;
    try {
      await api(`/api/agent/jobs/${currentJob.id}/save`, {}, "POST");
      currentJob.saved = true;
      $("#agent-modal-save").textContent = "已保存";
      $("#agent-modal-save").disabled = true;
      await refreshState();
    } catch (err) {
      showAlert(err.message);
    }
  });

  // 初始化
  renderChatStream();
  renderCallFlow(null);
  renderStages(defaultStages());
  refreshState();
  refreshK8s();
})();

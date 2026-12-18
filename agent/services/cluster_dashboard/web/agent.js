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
    agent: "Agent",
    k8s: "K8s API",
    steer: "引导网关",
    pcf_smf: "PCF / SMF",
    upf: "OAI UPF",
  };
  const LANE_X = { agent: 10, k8s: 30, steer: 50, pcf_smf: 70, upf: 90 };
  const TRACE_STAGE_NAMES = {
    decision: "编排决策", validate: "下发前校验", ...serviceStageNames, effective: "核验配置生效",
  };
  const DETAIL_STAGE_TITLES = {
    dispatch: `③ ${TRACE_STAGE_NAMES.dispatch}`,
    container: `④ ${TRACE_STAGE_NAMES.container}`,
    policy: `⑤ ${TRACE_STAGE_NAMES.policy}`,
  };
  const TRACE_LABELS = {
    decision: "模型 / 规则", validate: "6 项规则", dispatch: "Deployment PATCH",
    container: "Pod Ready", policy: "N5 / N4", effective: "状态回读", replan: "局部重规划",
  };
  const TRACE_STATUS = { done: "已完成", running: "进行中", fail: "失败", skip: "未执行", idle: "待运行" };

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
  let pendingResult = null;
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
      { id: "dispatch", index: 3, title: DETAIL_STAGE_TITLES.dispatch, status: "idle", summary: "待展开 DAG 波次并向 K8s 提交目标状态", elapsedMs: null, details: [] },
      { id: "container", index: 4, title: DETAIL_STAGE_TITLES.container, status: "idle", summary: "待判定 0→1 冷启动拉起或热实例复用", elapsedMs: null, details: [] },
      { id: "policy", index: 5, title: DETAIL_STAGE_TITLES.policy, status: "idle", summary: "待配置 UE 下行带宽", elapsedMs: null, details: [] },
      { id: "effective", index: 6, title: "⑥ 配置生效", status: "idle", summary: "待集群只读核验生效（到达 T_end 停表）", elapsedMs: null, details: [] },
    ];
  }

  function defaultCallFlowSteps(stages) {
    const map = Object.fromEntries((stages || defaultStages()).map((s) => [s.id, s]));
    return [
      { id: "cf-decision", stageIndex: "①", stageId: "decision", from: "agent", to: "agent", kind: "self", protocol: "Perception + LLM/Rule", title: "编排决策（感知 + 首轮方案生成）", subtitle: map.decision?.summary, elapsedMs: map.decision?.elapsedMs, status: map.decision?.status || "idle", evidence: { title: "① 编排决策证据", badge: fmtMs(map.decision?.elapsedMs), rows: ["等待提交量化业务需求起表（T_start）"], details: map.decision?.details || [] } },
      { id: "cf-validate", stageIndex: "②", stageId: "validate", from: "agent", to: "agent", kind: "self", protocol: "Deterministic Gate (6 Rules)", title: "下发前确定性安全校验", subtitle: map.validate?.summary, elapsedMs: map.validate?.elapsedMs, status: map.validate?.status || "idle", evidence: { title: "② 下发前校验回执", badge: fmtMs(map.validate?.elapsedMs), rows: ["核验引用绑定、新鲜度、来源、完整性、目录依赖与 10M 共享预算"], details: map.validate?.details || [] } },
      { id: "cf-dispatch", stageIndex: "③", stageId: "dispatch", from: "agent", to: "k8s", kind: "call", protocol: "DAG + AppsV1 PATCH", title: TRACE_STAGE_NAMES.dispatch, subtitle: map.dispatch?.summary, elapsedMs: map.dispatch?.elapsedMs, status: map.dispatch?.status || "idle", evidence: { title: "③ 下发指令证据", badge: fmtMs(map.dispatch?.elapsedMs), rows: ["展开拓扑波次并向 K8s 控制面提交 Deployment 目标状态"], details: map.dispatch?.details || [] } },
      { id: "cf-container", stageIndex: "④", stageId: "container", from: "k8s", to: "agent", kind: "return", protocol: "Pod Readiness (0→1 / 1/1)", title: TRACE_STAGE_NAMES.container, subtitle: map.container?.summary, elapsedMs: map.container?.elapsedMs, status: map.container?.status || "idle", evidence: { title: "④ 容器拉起或复用证据", badge: fmtMs(map.container?.elapsedMs), rows: ["区分第一次 0 副本冷启动拉起与第二次热实例直接复用"], details: map.container?.details || [] } },
      { id: "cf-policy", stageIndex: "⑤", stageId: "policy", from: "agent", to: "upf", via: ["steer", "pcf_smf"], kind: "call", protocol: "HTTP 健康检查 + N5/N4 PFCP", title: TRACE_STAGE_NAMES.policy, subtitle: map.policy?.summary, elapsedMs: map.policy?.elapsedMs, status: map.policy?.status || "idle", evidence: { title: "⑤ 参数配置证据", badge: fmtMs(map.policy?.elapsedMs), rows: ["配置 UE 下行带宽"], details: map.policy?.details || [] } },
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

  function renderConnection(step) {
    const from = LANE_X[step.from] ?? LANE_X.agent;
    const to = LANE_X[step.to] ?? LANE_X.agent;
    const label = esc(TRACE_LABELS[step.stageId] || step.protocol || "");
    const source = `<span class="cf-point cf-source" style="left:${from}%"></span>`;
    if (from === to) {
      return `${source}<span class="cf-caption cf-local" style="left:${from}%">${label}</span>`;
    }
    const via = (step.via || []).filter((id) => Number.isFinite(LANE_X[id]))
      .map((id) => `<span class="cf-point" style="left:${LANE_X[id]}%"></span>`).join("");
    return `<span class="cf-wire${step.kind === "return" ? " cf-return" : ""}" style="left:${Math.min(from, to)}%; width:${Math.abs(to - from)}%"></span>
      ${source}${via}<span class="cf-arrow${from > to ? " cf-arrow-left" : ""}" style="left:${to}%"></span>
      <span class="cf-caption" style="left:${(from + to) / 2}%">${label}</span>`;
  }

  function getCallFlowSteps(job) {
    if (job?.callFlow?.steps?.length) {
      const policy = job.stages?.find((stage) => stage.id === "policy");
      const effective = job.stages?.find((stage) => stage.id === "effective");
      return job.callFlow.steps.map((step) => {
        if (step.stageId === "policy") return {
          ...step,
          title: TRACE_STAGE_NAMES.policy,
          subtitle: policy?.summary ?? step.subtitle,
          protocol: "HTTP 健康检查 + N5/N4 PFCP",
          evidence: { ...step.evidence, title: "⑤ 参数配置证据", details: policy?.details ?? step.evidence?.details },
        };
        if (step.stageId === "effective" && job.mode === "live") return {
          ...step,
          subtitle: effective?.summary ?? step.subtitle,
          protocol: "只读核对",
          evidence: { ...step.evidence, details: effective?.details ?? step.evidence?.details },
        };
        return step;
      });
    }
    return defaultCallFlowSteps(job?.stages);
  }

  function renderCallFlow(job) {
    const host = $("#agent-callflow");
    if (!host) return;
    const steps = getCallFlowSteps(job);
    const focusedStep = host.contains(document.activeElement) ? document.activeElement.dataset.cfStep : null;
    if (!steps.some((s) => s.id === selectedStepId)) {
      selectedStepId = steps[0]?.id || "cf-decision";
    }

    const lanesHtml = LANE_IDS.map((id) => `<span>${esc(LANE_LABELS[id])}</span>`).join("");

    const rowsHtml = steps
      .map((st) => {
        const active = st.id === selectedStepId;
        const status = TRACE_STATUS[st.status] || TRACE_STATUS.idle;
        const title = TRACE_STAGE_NAMES[st.stageId] || st.title.split("（")[0];
        const duration = fmtMs(st.elapsedMs);
        const path = [st.from, ...(st.via || []), st.to].map((id) => LANE_LABELS[id]).filter(Boolean);
        const label = [st.stageIndex, title, status, duration, [...new Set(path)].join(" → ")].join("，");
        return `<button type="button" class="cf-row" data-cf-step="${esc(st.id)}" data-status="${esc(st.status)}" aria-pressed="${active}" aria-controls="agent-inspector" aria-label="${esc(label)}">
          <span class="cf-meta">
            <span class="cf-stage-name"><span class="${stageDotClass(st.status)}" title="${esc(status)}"></span>${esc(st.stageIndex)} ${esc(title)}</span>
            <span class="cf-stage-dur">${esc(duration)}</span>
          </span>
          <span class="cf-diagram" aria-hidden="true">${renderConnection(st)}</span>
        </button>`;
      })
      .join("");

    const failure = job?.status === "blocked" || job?.status === "failed"
      ? `<div class="cf-failure" role="status">${esc(job.error || job.summaryLines?.[0] || "编排未完成")}</div>` : "";

    host.innerHTML = `<div class="cf-grid">
      <div class="cf-header">
        <div class="cf-column-head"><span>阶段</span><span>耗时</span></div>
        <div class="cf-lanes-head">${lanesHtml}</div>
      </div>
      ${rowsHtml}
      ${failure}
    </div>`;
    if (focusedStep) {
      [...host.querySelectorAll("[data-cf-step]")].find((row) => row.dataset.cfStep === focusedStep)?.focus({ preventScroll: true });
    }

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
    const statusText = pv.status === "running" ? "验证中" : pv.status === "done" ? "已通过" : pv.status === "fail" ? "未通过" : "待验证";
    const extraDur = [];
    if (pv.iperfMs > 0) extraDur.push(`测速 ${fmtMs(pv.iperfMs)}`);
    if (pv.videoMs > 0) extraDur.push(`视频闭环 ${fmtMs(pv.videoMs)}`);
    const itemsHtml = (pv.items || []).length
      ? `<ul class="agent-post-list">${pv.items.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>`
      : `<div class="agent-muted">等待业务流核验返回…</div>`;

    box.innerHTML = `<div class="agent-post-head">
        <span>业务验证 <span class="agent-muted">${esc(statusText)}</span></span>
        ${extraDur.length ? `<span class="agent-muted">${esc(extraDur.join(" · "))}</span>` : ""}
      </div>
      ${itemsHtml}`;
    box.hidden = false;
  }

  function renderDetailGroup(group) {
    const items = (group.items || []).map((line) => {
      const label = group.group === "容器拉起与复用明细" ? line.replace(/^r3-/, "") : line;
      return `<li>${esc(label)}</li>`;
    }).join("");
    return `<div class="agent-detail-box"><h3>${esc(group.group)}</h3><ul>${items}</ul></div>`;
  }

  function renderInspector(step) {
    const host = $("#agent-inspector");
    if (!host || !step) return;
    const ev = step.evidence || { title: step.title, badge: fmtMs(step.elapsedMs), rows: [], details: [] };
    const details = ev.details || [];
    const rows = details.length && ["container", "policy"].includes(step.stageId) ? [] : (ev.rows || []);
    const rowsHtml = rows.length ? `<div class="agent-inspector-rows">${rows.map((r) => `<div>${esc(r)}</div>`).join("")}</div>` : "";
    const detailBoxes = details.slice(0, 2).map(renderDetailGroup).join("");

    host.innerHTML = `<div class="agent-inspector-head">
        <strong>${esc(TRACE_STAGE_NAMES[step.stageId] || ev.title || step.title)}</strong>
        ${step.protocol ? `<span class="agent-muted">${esc(step.protocol)}</span>` : ""}
      </div>
      ${detailBoxes ? `<div class="agent-inspector-details">${detailBoxes}</div>` : ""}
      ${rowsHtml && detailBoxes ? `<details class="agent-inspector-technical"><summary>技术证据</summary>${rowsHtml}</details>` : rowsHtml}`;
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
            ? st.details.map(renderDetailGroup).join("")
            : `<p class="agent-muted">暂无详细数据</p>`;
        return `<div class="agent-stage ${isOpen ? "open" : ""} ${st.status === "skip" ? "is-skip" : ""}" data-stage-id="${esc(st.id)}">
          <button type="button" class="agent-stage-head" data-stage-toggle="${esc(st.id)}">
            <div class="agent-stage-left">
              <span class="${stageDotClass(st.status)}"></span>
              <span class="agent-stage-title"${st.id === "container" ? ' title="拉取或者复用镜像"' : ""}>${esc(DETAIL_STAGE_TITLES[st.id] || st.title)}</span>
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

  function formatBusinessParameter(line) {
    const qos = line.match(/^(\S+) 原生保障（([^）]+)）：min=(None|[\d.]+) \/ max=(None|[\d.]+) Mbps → 队列 [^（]+（单步 ([\d.]+) ms）$/);
    if (qos) {
      const [, ue, action, min, max, elapsed] = qos;
      const limits = [];
      if (min !== "None") limits.push(`至少 ${Number(min)} Mbps`);
      if (max !== "None") limits.push(`上限 ${Number(max)} Mbps`);
      if (!limits.length) return line;
      const reused = action === "幂等复用既有策略";
      const result = reused ? "沿用现有保障" : action === "新建策略" ? "本轮首次配置" : "本轮完成配置";
      const timeLabel = reused ? "核对用时" : "配置用时";
      return `${ue} 下行${limits.join("、")}，${result}（${timeLabel} ${(Number(elapsed) / 1000).toFixed(2)} 秒）`;
    }
    const steering = line.match(/^业务引导（(\S+)）：网关 .* → 目标域 (edge|core) /)
      || line.match(/^引导网关就绪（(\S+)）：.*，计划目标域 (edge|core)，/);
    if (steering) {
      return `${steering[1]} 引导网关已就绪，计划转发到${steering[2] === "edge" ? "边缘节点" : "核心节点"}`;
    }
    return line;
  }

  function formatEffectiveStage(stage) {
    return {
      ...stage,
      summary: stage.status === "done" ? "业务配置已生效" : stage.summary,
      details: stage.details?.map((detail) => {
        if (detail.group !== "集群生效核验（T_end 停表）") return detail;
        const items = (detail.items || []).filter((line) => !line.startsWith("编排计时终点") && !line.startsWith("OAI UPF 活跃队列"))
          .map((line) => {
            const budget = line.match(/^共享下行预算：已预留 ([\d.]+) Mbps \/ 剩余 ([\d.]+) Mbps$/);
            return budget ? `已分配 ${Number(budget[1])} Mbps，还可分配 ${Number(budget[2])} Mbps` : line;
          });
        return { ...detail, group: "下行带宽", items };
      }).filter((detail) => detail.items?.length),
    };
  }

  function syncJobToUI(job, isLivePoll = false) {
    if (job?.stages?.some((stage) => stage.id === "policy")) {
      job = {
        ...job,
        stages: job.stages.map((stage) => stage.id === "policy" ? {
          ...stage,
          title: DETAIL_STAGE_TITLES.policy,
          summary: stage.status === "done" ? "UE 下行带宽配置完成"
            : stage.status === "running" ? "正在配置 UE 下行带宽…"
            : stage.summary?.replace("策略调整异常", "业务参数配置异常"),
          details: stage.details?.map((detail) => ["策略写入与调整明细", "带宽保障配置与网关检查明细"].includes(detail.group) ? {
            ...detail, group: "参数配置明细", items: detail.items?.map(formatBusinessParameter),
          } : detail),
        } : stage.id === "effective" && job.mode === "live" ? formatEffectiveStage(stage) : stage),
      };
    }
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
      // A modal in the hidden agent view would block interaction with the topology.
      if ($("#agent-view").classList.contains("active")) openFinishDialog(job);
      else pendingResult = job;
      refreshK8s();
    }
  }

  document.addEventListener("agent-view-open", () => {
    if (!pendingResult) return;
    const job = pendingResult;
    pendingResult = null;
    openFinishDialog(job);
  });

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
      .map((s) => `${DETAIL_STAGE_TITLES[s.id] || s.title}：${fmtMs(s.elapsedMs)}`);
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

  // Only live polling publishes progress. Selecting a saved run must never
  // change the live topology or start a new observation.
  function runMetadata(job) {
    return {id:job.id, turnIndex:job.turnIndex, startedAt:job.createdAt,
      finishedAt:job.finishedAt, status:job.status, retentionState:job.retentionState,
      stages:(job.stages || []).map(({id,status,elapsedMs}) => ({id,status,elapsedMs}))};
  }
  function publishProgress(job, submitted = false) {
    if (job?.mode !== "live") return;
    const stage = job.stages?.find(s => s.status === "running");
    document.dispatchEvent(new CustomEvent("network-progress", {detail: {
      ...runMetadata(job), submitted, running:job.status === "running", passed:job.passed,
      stage:stage?.id || job.phase, index:stage?.index, total:job.stages?.length,
    }}));
  }

  async function refreshState() {
    try {
      backend = await api("/api/agent/state");
      document.dispatchEvent(new CustomEvent("network-jobs", {detail:
        (backend.turns || []).filter(job => job.mode === "live").map(runMetadata)}));
      if (Array.isArray(backend.turns) && backend.turns.length) {
        sessionTurns = backend.turns;
      }
      renderSavedList(backend.saved);
      if (backend.activeJob && backend.activeJob.status === "running") {
        publishProgress(backend.activeJob);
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
        publishProgress(job);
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
      publishProgress(job, true);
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

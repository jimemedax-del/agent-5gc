"use strict";

(() => {
  // 严格沿用观测台配色：基础网元（深海蓝）与网络功能（青绿）
  const BASE_COL = "#2c5282";
  const NF_COL = "#1ca8a8";
  const ERR_COL = "#db5d64";

  const PRESETS = {
    dual: "为 UE1 开通边缘视频处理业务，要求下行带宽不低于 5 Mbps；\n同时为 UE2 开通核心网大传输业务，下行带宽限制在 4 Mbps 以内。",
    overbudget:
      "为 UE1 开通边缘视频处理业务要求下行不低于 7 Mbps；\n同时为 UE2 开通核心网大传输业务要求下行不低于 5 Mbps。",
    video_only:
      "为 UE1 开通边缘视频处理业务，引导至边缘节点处理并交付，下行保障 5 Mbps。",
  };

  let backend = null;
  let currentMode = "live";
  let currentProvider = "deepseek";
  let currentJob = null;
  let uploadedVideo = null;
  let pollTimer = null;
  let tickTimer = null;
  let pollFailCount = 0;
  let modalShownForJobId = null;
  const openStages = new Set();

  // 圆形拓扑实时状态
  const topo = {
    phase: "idle",
    upfLoad: 0,
    targetLoad: 0,
    dualFlow: true,
    k8sAvailable: false,
    videoActive: null,
    videoAlpha: 1,
    videoNode: "ran-test",
    cpuReservedM: null,
    cpuSavedPct: null,
    functions: {},
    metrics: {},
    selectedKey: null,
    hits: [],
    t: 0,
  };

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
      { id: "perceive", index: 1, title: "① 现场感知", status: "idle", summary: "待运行", elapsedMs: null, details: [] },
      { id: "plan", index: 2, title: "② 方案规划与校验", status: "idle", summary: "待运行", elapsedMs: null, details: [] },
      { id: "execute", index: 3, title: "③ 配置下发", status: "idle", summary: "待运行", elapsedMs: null, details: [] },
      { id: "measure", index: 4, title: "④ 业务实测与反馈", status: "idle", summary: "待运行", elapsedMs: null, details: [] },
      { id: "recover", index: 5, title: "⑤ 撤场与恢复", status: "idle", summary: "待运行", elapsedMs: null, details: [] },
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
    $("#agent-saved-count").textContent = `${list.length} 条`;
    const host = $("#agent-saved-list");
    if (!list.length) {
      host.innerHTML = `<p class="agent-muted">暂无已保存记录</p>`;
      return;
    }
    host.innerHTML = list
      .map((rec) => {
        const ok = rec.passed === true;
        return `<button type="button" class="agent-saved-item" data-saved-id="${esc(rec.id)}">
          <div>
            <div class="agent-saved-title">${esc(rec.title || rec.modeLabel || "编排记录")}</div>
            <div class="agent-saved-meta">${esc(rec.elapsedText || "—")} · ${esc((rec.savedAt || rec.createdAt || "").slice(5, 16).replace("T", " "))}</div>
          </div>
          <span class="agent-badge ${ok ? "ok" : "err"}">${ok ? "达标" : "拦截"}</span>
        </button>`;
      })
      .join("");
  }

  function updateHeaderPills() {
    if (!backend) return;
    const modelPill = $("#agent-model-pill");
    modelPill.innerHTML = `<span class="agent-dot ${backend.configured ? "ok" : "err"}"></span>${backend.configured ? "DeepSeek 就绪" : "未配置密钥"}`;
    const busy = Boolean(backend.clusterBusy || (currentJob && currentJob.status === "running" && currentJob.mode === "live"));
    const clusterPill = $("#agent-cluster-pill");
    clusterPill.innerHTML = `<span class="agent-dot ${busy ? "busy" : "ok"}"></span>${busy ? "集群占用中" : "集群空闲"}`;
    $("#agent-run-btn").disabled = Boolean(currentJob && currentJob.status === "running");
  }

  function syncJobToUI(job, isLivePoll = false) {
    currentJob = job;
    if (!job) {
      topo.phase = "idle";
      topo.targetLoad = 0;
      $("#agent-elapsed").textContent = "总耗时：—";
      $("#agent-topo-phase").textContent = "集群空闲";
      renderStages(defaultStages());
      updateHeaderPills();
      return;
    }

    topo.phase = job.phase || "idle";
    topo.targetLoad = Number(job.topoLoad || 0);
    topo.dualFlow = Boolean(job.dualFlow);
    topo.metrics = job.topoMetrics || {};

    const phaseText = {
      idle: "集群空闲",
      perceive: "现场感知中",
      plan: "规划与校验中",
      execute: "配置下发中",
      measure: "业务实测中",
      recover: "撤场恢复中",
      blocked: "安全校验拦截",
    };
    $("#agent-topo-phase").textContent = phaseText[topo.phase] || "集群空闲";
    if (job.status === "running" && job.createdAt) {
      const sec = Math.max(0, (Date.now() - Date.parse(job.createdAt)) / 1000);
      $("#agent-elapsed").textContent = `已用时：${sec.toFixed(1)} s`;
    } else {
      $("#agent-elapsed").textContent = `总耗时：${job.elapsedText || "—"}`;
    }

    // 自动展开失败或刚完成的关键阶段
    (job.stages || []).forEach((st) => {
      if (st.status === "fail") openStages.add(st.id);
    });
    renderStages(job.stages);
    updateHeaderPills();

    if (isLivePoll && job.status !== "running" && modalShownForJobId !== job.id) {
      modalShownForJobId = job.id;
      openFinishDialog(job);
    }
  }

  function openFinishDialog(job) {
    const dlg = $("#agent-finish-dialog");
    if (!dlg) return;
    const ok = job.passed === true;
    const badge = $("#agent-modal-badge");
    badge.textContent = ok ? "已通过" : job.status === "blocked" ? "已拦截" : "执行异常";
    badge.className = `agent-badge ${ok ? "ok" : "err"}`;
    $("#agent-modal-title").textContent = ok
      ? `编排已完成（${job.modeLabel}）`
      : job.status === "blocked"
        ? "方案未通过校验"
        : "编排执行中断";
    const lines = job.summaryLines && job.summaryLines.length ? job.summaryLines : [job.error || "可导出完整 JSON 报告查看细节。"];
    $("#agent-modal-summary").innerHTML = lines.map((l) => `<div>• ${esc(l)}</div>`).join("");
    $("#agent-modal-save").disabled = Boolean(job.saved);
    $("#agent-modal-save").textContent = job.saved ? "已保存" : "保存记录";
    if (!dlg.open) dlg.showModal();
  }

  async function refreshState() {
    try {
      backend = await api("/api/agent/state");
      renderSavedList(backend.saved);
      if (backend.activeJob) {
        syncJobToUI(backend.activeJob, false);
        startPolling(backend.activeJob.id);
      } else {
        updateHeaderPills();
      }
    } catch (err) {
      showAlert(err.message);
    }
  }

  async function refreshK8s() {
    try {
      const st = await api("/api/agent/k8s");
      applyK8sStatus(st);
      showK8sNote(st.available ? "" : `容器状态未知：${st.reason || "集群不可达"}`);
    } catch (err) {
      applyK8sStatus({ available: false });
      showK8sNote(`容器状态未知：${err.message}`);
    }
  }

  function applyK8sStatus(st) {
    topo.k8sAvailable = st.available === true;
    topo.videoActive = topo.k8sAvailable ? Boolean(st.videoActive) : null;
    topo.videoNode = st.videoNode || "ran-test";
    topo.cpuReservedM = st.cpuReservedM ?? null;
    topo.cpuSavedPct = st.cpuSavedPct ?? null;
    topo.functions = st.functions || {};
    updateUtilLabel();
    if (topo.selectedKey) showNodePopup(topo.selectedKey);
  }

  function updateUtilLabel() {
    const nodeText = topo.videoNode === "lhm-virtual-machine" ? "VM1" : "VM3";
    const video = topo.functions.video_process;
    $("#agent-topo-util").textContent = topo.k8sAvailable
      ? `功能 CPU 预留 ${topo.cpuReservedM}m · 节省 ${topo.cpuSavedPct}% · 边缘视频处理：${topo.videoActive ? `${nodeText}（${video?.ready ? "运行中" : "未就绪"}）` : "休眠"}`
      : "容器状态未知 · 资源预留未知";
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
      if (currentJob && currentJob.id === jobId && currentJob.status === "running" && currentJob.createdAt) {
        const sec = Math.max(0, (Date.now() - Date.parse(currentJob.createdAt)) / 1000);
        $("#agent-elapsed").textContent = `已用时：${sec.toFixed(1)} s`;
      }
    }, 300);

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
        pollTimer = setTimeout(pollOnce, 1000);
      } catch (err) {
        pollFailCount += 1;
        if (pollFailCount >= 12) {
          stopPolling();
          showAlert(`状态轮询中断（${err.message}），请刷新页面查看最终结果。`);
          $("#agent-run-btn").disabled = false;
          return;
        }
        pollTimer = setTimeout(pollOnce, 1500);
      }
    }
    pollTimer = setTimeout(pollOnce, 800);
  }

  // ========= 圆形几何拓扑 Canvas（基础网元蓝 + 网络功能青绿） =========
  const canvas = $("#agent-topo-canvas");
  const ctx = canvas ? canvas.getContext("2d") : null;

  function drawOrb(x, y, r, color, label, sub, dashed = false, alpha = 1) {
    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.beginPath();
    ctx.arc(x, y, r, 0, Math.PI * 2);
    ctx.fillStyle = "#ffffff";
    ctx.fill();
    if (dashed) ctx.setLineDash([4, 3]);
    ctx.lineWidth = 2;
    ctx.strokeStyle = color;
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = "#1d2d46";
    ctx.font = '600 11px "Segoe UI", "Microsoft YaHei", sans-serif';
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(label, x, sub ? y - 5 : y);
    if (sub) {
      ctx.fillStyle = color;
      ctx.font = '500 9.5px "Segoe UI", "Microsoft YaHei", sans-serif';
      ctx.fillText(sub, x, y + 7);
    }
    ctx.restore();
  }

  function drawCurve(ax, ay, bx, by, bend, color, width, dashed = false) {
    const mx = (ax + bx) / 2;
    const my = (ay + by) / 2 + bend;
    ctx.save();
    ctx.beginPath();
    if (dashed) ctx.setLineDash([5, 5]);
    ctx.moveTo(ax, ay);
    ctx.quadraticCurveTo(mx, my, bx, by);
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.stroke();
    ctx.restore();
    return { mx, my };
  }

  function drawPacket(ax, ay, bx, by, bend, frac, color) {
    const mx = (ax + bx) / 2;
    const my = (ay + by) / 2 + bend;
    for (let k = 0; k < 4; k++) {
      const t = frac - k * 0.03;
      if (t < 0 || t > 1) continue;
      const u = 1 - t;
      const px = u * u * ax + 2 * u * t * mx + t * t * bx;
      const py = u * u * ay + 2 * u * t * my + t * t * by;
      ctx.save();
      ctx.globalAlpha = 1 - k * 0.24;
      ctx.beginPath();
      ctx.arc(px, py, 4.2 - k * 0.7, 0, Math.PI * 2);
      ctx.fillStyle = color;
      ctx.fill();
      ctx.restore();
    }
  }

  function drawLinkPill(x, y, text, color) {
    ctx.save();
    ctx.font = '600 10px ui-monospace, SFMono-Regular, Consolas, monospace';
    const w = ctx.measureText(text).width + 12;
    const h = 18;
    ctx.beginPath();
    ctx.roundRect(x - w / 2, y - h / 2, w, h, 9);
    ctx.fillStyle = "rgba(255, 255, 255, 0.94)";
    ctx.fill();
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.2;
    ctx.stroke();
    ctx.fillStyle = color;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(text, x, y + 0.5);
    ctx.restore();
  }

  function podReady(comp) {
    const pods = window.data?.pods;
    if (!Array.isArray(pods) || !pods.length) return true;
    const matched = pods.filter((p) => p.component === comp);
    return !matched.length || matched.every((p) => p.ready);
  }

  function nodeReady(name) {
    const nodes = window.data?.nodes;
    if (!Array.isArray(nodes) || !nodes.length) return true;
    const n = nodes.find((item) => item.name === name);
    return !n || n.ready;
  }

  function fnReady(key) {
    const fn = topo.functions?.[key];
    if (!fn) return false;
    return Boolean(fn.ready);
  }

  function showNodePopup(key) {
    const pop = $("#agent-node-pop");
    if (!pop) return;
    if (!key) {
      topo.selectedKey = null;
      pop.hidden = true;
      return;
    }
    topo.selectedKey = key;
    const pods = Array.isArray(window.data?.pods) ? window.data.pods : [];
    const byComp = (c) => pods.find((p) => p.component === c);
    const fn = (k) => topo.functions?.[k];
    const infoMap = {
      "5gc": () => {
        const cps = pods.filter((p) => ["AMF", "SMF", "PCF", "NRF", "AUSF"].includes(p.component));
        const ok = cps.filter((p) => p.ready).length;
        return {
          title: "5GC 控制面",
          rows: [
            "类别：基础网元",
            "节点：VM1 核心节点",
            `状态：${cps.length ? `${ok}/${cps.length} 核心网元就绪` : "就绪"}`,
          ],
        };
      },
      upf: () => {
        const p = byComp("UPF");
        return {
          title: "UPF 用户面",
          rows: [
            "类别：基础网元（原生 QoS 底座）",
            "节点：VM2 用户面节点",
            `状态：${p ? (p.ready ? "就绪" : "异常") : "就绪"} · 共享下行 10.0 Mbps`,
            `当前负载：${(topo.upfLoad * 10).toFixed(1)} / 10.0 Mbps`,
          ],
        };
      },
      gnb: () => {
        const p = byComp("gNB");
        return {
          title: "gNB 无线接入",
          rows: ["类别：基础网元", "节点：VM3 边缘节点", `状态：${p ? (p.ready ? "就绪" : "异常") : "就绪"}`],
        };
      },
      ue1: () => {
        const p = byComp("UE1");
        const ip = p?.telemetry?.interfaces?.[0]?.addresses?.[0] || "10.60.0.x";
        const rate = topo.metrics?.ue1Mbps != null ? `${topo.metrics.ue1Mbps.toFixed(2)} Mbps` : "暂无实测";
        return {
          title: "UE1 终端",
          rows: ["类别：基础网元", "节点：VM3 边缘节点", `隧道地址：${ip}`, `最近下行实测：${rate}`],
        };
      },
      ue2: () => {
        const p = byComp("UE2");
        const ip = p?.telemetry?.interfaces?.[0]?.addresses?.[0] || "10.60.0.x";
        const rate = topo.metrics?.ue2Mbps != null ? `${topo.metrics.ue2Mbps.toFixed(2)} Mbps` : "暂无实测";
        return {
          title: "UE2 终端",
          rows: ["类别：基础网元", "节点：VM3 边缘节点", `隧道地址：${ip}`, `最近下行实测：${rate}`],
        };
      },
      identify: () => {
        const f = fn("identify");
        return {
          title: "流量识别",
          rows: [
            "类别：网络功能（容器化）",
            `节点：${f?.nodeName ? (f.nodeName === "ran-test" ? "VM3 边缘节点" : "VM1 核心节点") : "未知／未分配"}`,
            `状态：${f ? `${f.readyReplicas}/${f.desiredReplicas} ${f.ready ? "运行中" : "未就绪"}` : "未知"}`,
            `配额：${f ? `${f.cpuRequestM}m CPU / ${f.memRequestMi}Mi` : "未知"}`,
          ],
        };
      },
      steer: () => {
        const f = fn("steer");
        return {
          title: "业务引导",
          rows: [
            "类别：网络功能（容器化）",
            `节点：${f?.nodeName ? (f.nodeName === "ran-test" ? "VM3 边缘节点" : "VM1 核心节点") : "未知／未分配"}`,
            `状态：${f ? `${f.readyReplicas}/${f.desiredReplicas} ${f.ready ? "运行中" : "未就绪"}` : "未知"}`,
            `配额：${f ? `${f.cpuRequestM}m CPU / ${f.memRequestMi}Mi` : "未知"}`,
          ],
        };
      },
      assure: () => ({
        title: "原生保障",
        rows: ["类别：网络功能（控制面常驻）", "节点：VM1 核心节点", "控制路径：PCF → SMF → PFCP → UPF"],
      }),
      video: () => {
        const f = fn("video_process");
        const nodeText = topo.videoNode === "lhm-virtual-machine" ? "VM1 核心节点" : "VM3 边缘节点";
        return {
          title: "边缘视频处理",
          rows: [
            "类别：网络功能（支持休眠与迁移）",
            `当前节点：${!topo.k8sAvailable ? "未知" : topo.videoActive ? (f?.nodeName ? nodeText : "未分配") : "已休眠释放"}`,
            `状态：${f ? `${f.readyReplicas}/${f.desiredReplicas} ${f.ready ? "运行中" : f.desiredReplicas > 0 ? "未就绪" : "休眠"}` : "未知"}`,
            `配额：${f ? `${f.cpuRequestM}m CPU / ${f.memRequestMi}Mi` : "未知"}`,
          ],
        };
      },
    };
    const dataObj = (infoMap[key] || (() => ({ title: key, rows: [] })))();
    pop.innerHTML = `<div class="agent-node-pop-head"><strong>${esc(dataObj.title)}</strong><button type="button" class="agent-node-pop-close" aria-label="关闭">×</button></div><div class="agent-node-pop-rows">${dataObj.rows.map((r) => `<div>${esc(r)}</div>`).join("")}</div>`;
    pop.hidden = false;
  }

  function renderTopoFrame() {
    if (ctx && canvas && canvas.offsetParent !== null) {
      const dpr = window.devicePixelRatio || 1;
      const rect = canvas.getBoundingClientRect();
      if (rect.width > 10 && rect.height > 10) {
        if (canvas.width !== Math.round(rect.width * dpr) || canvas.height !== Math.round(rect.height * dpr)) {
          canvas.width = Math.round(rect.width * dpr);
          canvas.height = Math.round(rect.height * dpr);
        }
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        const w = rect.width;
        const h = rect.height;
        ctx.clearRect(0, 0, w, h);

        topo.t += 0.018;
        topo.videoAlpha += ((topo.videoActive ? 1 : 0.38) - topo.videoAlpha) * 0.14;
        topo.upfLoad += (topo.targetLoad - topo.upfLoad) * 0.08;
        topo.hits = [];

        const cy = h * 0.48;
        const vm1 = { x: w * 0.20, y: cy, r: Math.min(w * 0.145, 94), name: "lhm-virtual-machine" };
        const vm2 = { x: w * 0.50, y: cy, r: Math.min(w * 0.112, 72), name: "worker-upf" };
        const vm3 = { x: w * 0.80, y: cy, r: Math.min(w * 0.145, 94), name: "ran-test" };

        drawCurve(vm1.x + vm1.r, vm1.y, vm2.x - vm2.r, vm2.y, 0, "#d4dce8", 1.8, false);
        drawCurve(vm2.x + vm2.r, vm2.y, vm3.x - vm3.r, vm3.y, 0, "#d4dce8", 1.8, false);
        ctx.fillStyle = "#7b8799";
        ctx.font = "500 10px monospace";
        ctx.textAlign = "center";
        ctx.fillText("N4 / N6", (vm1.x + vm1.r + vm2.x - vm2.r) / 2, cy - 10);
        ctx.fillText("N3", (vm2.x + vm2.r + vm3.x - vm3.r) / 2, cy - 10);

        [
          { n: vm1, title: "VM1 核心节点" },
          { n: vm2, title: "VM2 用户面节点" },
          { n: vm3, title: "VM3 边缘节点" },
        ].forEach(({ n, title }) => {
          const ok = nodeReady(n.name);
          if (topo.phase === "perceive") {
            const p = (topo.t * 0.9) % 1;
            ctx.save();
            ctx.beginPath();
            ctx.arc(n.x, n.y, n.r + p * 22, 0, Math.PI * 2);
            ctx.strokeStyle = NF_COL;
            ctx.globalAlpha = (1 - p) * 0.55;
            ctx.lineWidth = 2;
            ctx.stroke();
            ctx.restore();
          }
          ctx.save();
          ctx.beginPath();
          ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
          ctx.fillStyle = ok ? "rgba(255, 255, 255, 0.55)" : "rgba(219, 93, 100, 0.08)";
          ctx.fill();
          ctx.setLineDash([5, 5]);
          ctx.lineWidth = 1.4;
          ctx.strokeStyle = ok ? "#cbd5e1" : ERR_COL;
          ctx.stroke();
          ctx.restore();

          ctx.fillStyle = ok ? "#1d2d46" : ERR_COL;
          ctx.font = '600 11.5px "Segoe UI", "Microsoft YaHei", sans-serif';
          ctx.textAlign = "center";
          ctx.fillText(ok ? title : `${title}（异常）`, n.x, n.y - n.r - 11);
        });

        const addOrb = (key, x, y, r, color, label, sub, dashed = false, alpha = 1) => {
          topo.hits.push({ key, x, y, r });
          drawOrb(x, y, r, color, label, sub, dashed, alpha);
        };

        const p5gc = { x: vm1.x - vm1.r * 0.38, y: vm1.y - vm1.r * 0.34 };
        const pId = { x: vm1.x + vm1.r * 0.38, y: vm1.y - vm1.r * 0.34 };
        const pStr = { x: vm1.x + vm1.r * 0.38, y: vm1.y + vm1.r * 0.36 };
        const pAsr = { x: vm1.x - vm1.r * 0.38, y: vm1.y + vm1.r * 0.36 };
        const cpOk = podReady("AMF") && podReady("SMF") && podReady("PCF");
        addOrb("5gc", p5gc.x, p5gc.y, 24, cpOk ? BASE_COL : ERR_COL, "5GC", cpOk ? "控制面" : "异常");
        addOrb("identify", pId.x, pId.y, 22, fnReady("identify") ? NF_COL : ERR_COL, "流量识别", "");
        addOrb("steer", pStr.x, pStr.y, 22, fnReady("steer") ? NF_COL : ERR_COL, "业务引导", "");
        addOrb("assure", pAsr.x, pAsr.y, 22, NF_COL, "原生保障", "");

        const upfR = 34;
        const blocked = topo.phase === "blocked";
        const upfOk = podReady("UPF");
        addOrb("upf", vm2.x, vm2.y, upfR, blocked || !upfOk ? ERR_COL : BASE_COL, "UPF", `${(topo.upfLoad * 10).toFixed(1)}/10M`);
        ctx.save();
        ctx.beginPath();
        ctx.arc(vm2.x, vm2.y, upfR + 8, 0, Math.PI * 2);
        ctx.strokeStyle = "#dfe6ef";
        ctx.lineWidth = 4;
        ctx.stroke();
        if (topo.upfLoad > 0.01 || blocked) {
          const pct = blocked ? 1 : Math.min(1, topo.upfLoad);
          ctx.beginPath();
          ctx.arc(vm2.x, vm2.y, upfR + 8, -Math.PI / 2, -Math.PI / 2 + Math.PI * 2 * pct);
          ctx.strokeStyle = blocked ? ERR_COL : NF_COL;
          ctx.lineWidth = 4;
          ctx.lineCap = "round";
          ctx.stroke();
        }
        ctx.restore();

        const pGnb = { x: vm3.x + vm3.r * 0.38, y: vm3.y - vm3.r * 0.34 };
        const pUe1 = { x: vm3.x + vm3.r * 0.38, y: vm3.y + vm3.r * 0.36 };
        const pUe2 = { x: vm3.x - vm3.r * 0.25, y: vm3.y + vm3.r * 0.46 };
        addOrb("gnb", pGnb.x, pGnb.y, 21, podReady("gNB") ? BASE_COL : ERR_COL, "gNB", "");
        addOrb("ue1", pUe1.x, pUe1.y, 19, podReady("UE1") ? BASE_COL : ERR_COL, "UE1", "");
        addOrb("ue2", pUe2.x, pUe2.y, 19, podReady("UE2") ? BASE_COL : ERR_COL, "UE2", "");

        const vx = topo.videoNode === "lhm-virtual-machine" ? vm1.x : vm3.x - vm3.r * 0.36;
        const vy = topo.videoNode === "lhm-virtual-machine" ? vm1.y : vm3.y - vm3.r * 0.26;
        addOrb(
          "video",
          vx,
          vy,
          25,
          topo.videoActive ? NF_COL : "#94a3b8",
          "边缘视频",
          !topo.k8sAvailable ? "未知" : topo.videoActive ? (topo.functions.video_process?.ready ? "运行中" : "未就绪") : "休眠",
          !topo.videoActive,
          topo.videoAlpha,
        );

        const showFlow = topo.phase === "execute" || topo.phase === "measure";
        const hasUe1Rate = topo.metrics?.ue1Mbps != null;
        const hasUe2Rate = topo.metrics?.ue2Mbps != null;

        if (showFlow || hasUe1Rate) {
          drawCurve(pStr.x, pStr.y, vm2.x, vm2.y, -44, NF_COL, 1.8, true);
          drawCurve(vm2.x, vm2.y, vx, vy, -44, NF_COL, 1.8, true);
          if (showFlow) {
            const f1 = (topo.t * 0.72) % 1;
            const f2 = (topo.t * 0.72 + 0.5) % 1;
            drawPacket(pStr.x, pStr.y, vm2.x, vm2.y, -44, f1, NF_COL);
            drawPacket(vm2.x, vm2.y, vx, vy, -44, f2, NF_COL);
          }
          if (hasUe1Rate) {
            drawLinkPill((vm2.x + vx) / 2, (vm2.y + vy) / 2 - 28, `UE1 ${topo.metrics.ue1Mbps.toFixed(2)} Mbps`, NF_COL);
          }
        }
        if ((showFlow && topo.dualFlow) || hasUe2Rate) {
          drawCurve(p5gc.x, p5gc.y, vm2.x, vm2.y, 46, BASE_COL, 1.8, true);
          drawCurve(vm2.x, vm2.y, pUe2.x, pUe2.y, 46, BASE_COL, 1.8, true);
          if (showFlow) {
            const f1 = (topo.t * 0.72) % 1;
            const f2 = (topo.t * 0.72 + 0.5) % 1;
            drawPacket(p5gc.x, p5gc.y, vm2.x, vm2.y, 46, f2, BASE_COL);
            drawPacket(vm2.x, vm2.y, pUe2.x, pUe2.y, 46, f1, BASE_COL);
          }
          if (hasUe2Rate) {
            drawLinkPill((vm2.x + pUe2.x) / 2, (vm2.y + pUe2.y) / 2 + 26, `UE2 ${topo.metrics.ue2Mbps.toFixed(2)} Mbps`, BASE_COL);
          }
        }
      }
    }
    requestAnimationFrame(renderTopoFrame);
  }

  canvas?.addEventListener("mousemove", (e) => {
    const rect = canvas.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const my = e.clientY - rect.top;
    const hit = topo.hits.find((h) => Math.hypot(mx - h.x, my - h.y) <= h.r + 3);
    canvas.style.cursor = hit ? "pointer" : "default";
  });

  canvas?.addEventListener("click", (e) => {
    const rect = canvas.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const my = e.clientY - rect.top;
    const hit = topo.hits.find((h) => Math.hypot(mx - h.x, my - h.y) <= h.r + 3);
    showNodePopup(hit ? hit.key : null);
  });

  $("#agent-node-pop")?.addEventListener("click", (e) => {
    if (e.target.closest(".agent-node-pop-close")) showNodePopup(null);
  });

  // ========= 事件绑定 =========
  $$("[data-agent-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      currentMode = btn.dataset.agentMode;
      $$("[data-agent-mode]").forEach((b) => b.classList.toggle("active", b === btn));
      $("#agent-live-opts").hidden = currentMode !== "live";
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
    if (allOpen) ["perceive", "plan", "execute", "measure", "recover"].forEach((id) => openStages.add(id));
    renderStages(currentJob?.stages);
  });

  $("#agent-saved-list")?.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-saved-id]");
    if (!btn) return;
    try {
      const job = await api(`/api/agent/jobs/${btn.dataset.savedId}`);
      openStages.clear();
      openStages.add("plan");
      syncJobToUI(job, false);
    } catch (err) {
      showAlert(err.message);
    }
  });

  $("#agent-run-btn")?.addEventListener("click", async () => {
    showAlert("");
    const lines = $("#agent-input")
      .value.split(/\n+/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (!lines.length) {
      showAlert("请输入至少一条业务需求。");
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
      openStages.add("perceive");
      openStages.add("plan");
      modalShownForJobId = null;
      const job = await api("/api/agent/run", payload, "POST");
      syncJobToUI(job, false);
      startPolling(job.id);
    } catch (err) {
      showAlert(err.message);
    }
  });

  $("#agent-reset-btn")?.addEventListener("click", () => {
    stopPolling();
    showAlert("");
    openStages.clear();
    syncJobToUI(null, false);
  });

  async function runK8sAction(action) {
    showAlert("");
    showK8sNote("正在操作集群容器，请稍候…");
    $("#agent-k8s-toggle").disabled = true;
    $("#agent-k8s-migrate").disabled = true;
    try {
      const res = await api("/api/agent/k8s/action", { action }, "POST");
      if (res.k8s) {
        applyK8sStatus(res.k8s);
      }
      showK8sNote(res.message || "操作已完成");
    } catch (err) {
      showK8sNote("");
      showAlert(err.message);
    } finally {
      $("#agent-k8s-toggle").disabled = false;
      $("#agent-k8s-migrate").disabled = false;
    }
  }

  $("#agent-k8s-toggle")?.addEventListener("click", () => runK8sAction("toggle_video"));
  $("#agent-k8s-migrate")?.addEventListener("click", () => runK8sAction("migrate_video"));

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
      $("#agent-finish-dialog").close();
    } catch (err) {
      showAlert(err.message);
    }
  });

  // 初始化
  renderStages(defaultStages());
  refreshState();
  refreshK8s();
  requestAnimationFrame(renderTopoFrame);
})();

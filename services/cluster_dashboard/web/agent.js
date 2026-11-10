"use strict";

(() => {
  const welcome = $("#agent-messages").innerHTML;
  const labels = {
    idle: "可以提问",
    initializing: "正在初始化",
    running: "正在分析与调用工具",
    "waiting-for-input": "等待操作确认",
    done: "本轮已完成",
    exited: "会话已退出",
  };
  let backend = null;
  let sessions = [];
  let selected = null;
  let snapshot = null;
  let stream = null;
  let connected = false;
  let submitting = false;
  let pending = null;
  let syncing = false;
  const expanded = new Set();

  // Escape first. Model output never enters the page as executable HTML.
  function inline(text) {
    return esc(text)
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  }

  function markdown(text) {
    const blocks = String(text ?? "").split("```");
    return blocks
      .map((block, index) => {
        if (index % 2) {
          return `<pre><code>${esc(block.replace(/^[a-zA-Z0-9_-]*\n/, ""))}</code></pre>`;
        }
        const lines = block.split("\n");
        const output = [];
        for (let i = 0; i < lines.length; i++) {
          const line = lines[i];
          if (/^\s*\|.*\|\s*$/.test(line)) {
            const rows = [];
            while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) {
              const cells = lines[i].trim().slice(1, -1).split("|");
              if (!cells.every((cell) => /^\s*:?-+:?\s*$/.test(cell))) {
                const tag = rows.length ? "td" : "th";
                rows.push(
                  `<tr>${cells.map((cell) => `<${tag}>${inline(cell.trim())}</${tag}>`).join("")}</tr>`,
                );
              }
              i++;
            }
            i--;
            output.push(
              `<div class="agent-table-wrap"><table>${rows.join("")}</table></div>`,
            );
          } else if (/^#{1,6}\s/.test(line)) {
            output.push(`<h3>${inline(line.replace(/^#{1,6}\s+/, ""))}</h3>`);
          } else if (/^\s*[-*]\s+/.test(line)) {
            output.push(
              `<ul><li>${inline(line.replace(/^\s*[-*]\s+/, ""))}</li></ul>`,
            );
          } else if (line.trim()) {
            output.push(`<p>${inline(line)}</p>`);
          }
        }
        return output.join("");
      })
      .join("");
  }

  function alertMessage(message = "") {
    $("#agent-alert").textContent = message;
    $("#agent-alert").hidden = !message;
  }

  async function api(path, value) {
    const options =
      value === undefined
        ? {}
        : {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "X-Agent-Token": backend?.token || "",
            },
            body: JSON.stringify(value),
          };
    const response = await fetch(`/api/agent/${path}`, options);
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "服务暂时不可用");
    return result;
  }

  function updateControls() {
    const ready = backend?.running && connected && selected;
    const state = snapshot?.agentState;
    const awaitingTurn = (snapshot?.messages || []).at(-1)?.Source === "user";
    const canSend =
      ready &&
      ["idle", "done"].includes(state) &&
      !awaitingTurn &&
      !submitting &&
      !pending;
    $("#agent-input").disabled = !canSend;
    $("#agent-send").disabled = !canSend || !$("#agent-input").value.trim();
    $("#agent-new").disabled = !backend?.running || submitting;
    $("#agent-rename").disabled = !ready || submitting;
    $("#agent-delete").disabled = !canSend;
    $("#agent-connect").disabled = submitting || !backend?.enabled;
    $("#agent-connect").innerHTML =
      `${icon("refresh")}${backend?.running ? "同步连接" : "连接智能体"}`;
    const status = $("#agent-status");
    status.classList.toggle("connected", Boolean(ready));
    status.textContent =
      submitting || pending || awaitingTurn
        ? "正在提交，请稍候"
        : ready
          ? labels[state] || "正在同步"
          : backend?.running
            ? "正在同步会话"
            : "等待连接";
    $$("[data-agent-choice]").forEach((button) => {
      button.disabled = !ready || submitting || Boolean(pending);
    });
  }

  function renderSessions() {
    $("#agent-session-list").innerHTML = sessions.length
      ? sessions
          .map(
            (session) =>
              `<button type="button" class="agent-session ${session.id === selected ? "active" : ""}" data-agent-session="${esc(session.id)}"><strong>${esc(session.name.replace(/^Session /, "会话 "))}</strong><small>${esc(labels[session.state] || session.state)}</small></button>`,
          )
          .join("")
      : '<p class="agent-muted">暂无会话，点击新建开始</p>';
    $("#agent-session-title").textContent =
      sessions
        .find((session) => session.id === selected)
        ?.name.replace(/^Session /, "会话 ") || "开始一次网络对话";
  }

  function payloadText(payload) {
    return typeof payload === "string"
      ? payload
      : JSON.stringify(payload, null, 2);
  }

  function renderMessages() {
    const container = $("#agent-messages");
    const atBottom =
      container.scrollHeight - container.scrollTop - container.clientHeight <
      90;
    const oldScroll = container.scrollTop;
    const messages = snapshot?.messages || [];
    const choices = messages.filter(
      (message) => message.Type === "user-choice-request",
    );
    const activeChoice =
      snapshot?.agentState === "waiting-for-input" ? choices.at(-1)?.ID : null;
    container.innerHTML = messages.length
      ? messages
          .map((message) => {
            const user = message.Source === "user";
            const type = message.Type;
            let body;
            if (type === "user-input-request") return "";
            if (type === "tool-call-request" || type === "tool-call-response") {
              const title =
                type === "tool-call-request"
                  ? "工具调用 · 查看命令"
                  : "执行结果 · 展开原始输出";
              body = `<details class="agent-tool" data-agent-detail="${esc(message.ID)}" ${expanded.has(message.ID) ? "open" : ""}><summary>${esc(title)}</summary><pre>${esc(payloadText(message.Payload))}</pre></details>`;
            } else if (type === "user-choice-request") {
              const active = message.ID === activeChoice;
              const prompt =
                message.Payload?.Prompt || payloadText(message.Payload);
              const commands = prompt
                .split("\n")
                .filter((line) => /^\s*\*\s/.test(line))
                .map((line) => line.replace(/^\s*\*\s*/, ""));
              body = `<div class="agent-approval"><h3>${icon("shield")} ${active ? "需要你确认本次操作" : "操作确认记录"}</h3><p>请核对下面的命令、目标资源和影响，再决定是否执行。</p><pre>${esc(commands.length ? commands.join("\n") : prompt)}</pre><details class="agent-tool"><summary>查看原始确认内容</summary><pre>${esc(payloadText(message.Payload))}</pre></details>${active ? `<div class="agent-approval-actions"><button type="button" class="button primary" data-agent-choice="1" data-message-id="${esc(message.ID)}">同意本次</button><button type="button" class="button" data-agent-choice="3" data-message-id="${esc(message.ID)}">拒绝</button></div>` : '<p class="agent-approval-resolved">本次确认已结束，请以随后执行结果为准。</p>'}</div>`;
            } else if (type === "error") {
              const original = payloadText(message.Payload);
              const text =
                original ===
                "Operation was skipped. User declined to run this operation."
                  ? "你已拒绝本次操作，命令已跳过。"
                  : original;
              body = `<div class="agent-alert">${esc(text)}</div>`;
            } else {
              body = user
                ? esc(payloadText(message.Payload))
                : markdown(payloadText(message.Payload));
            }
            return `<article class="agent-message ${user ? "user" : "assistant"}" data-agent-message="${esc(message.ID)}"><div class="agent-message-heading"><strong>${user ? "你" : "5GC智能体"}</strong><time>${esc(time(message.Timestamp))}</time></div><div class="agent-message-body">${body}</div></article>`;
          })
          .join("")
      : welcome;
    $$("[data-agent-detail]", container).forEach((detail) => {
      detail.addEventListener("toggle", () => {
        if (detail.open) expanded.add(detail.dataset.agentDetail);
        else expanded.delete(detail.dataset.agentDetail);
      });
    });
    container.scrollTop = atBottom ? container.scrollHeight : oldScroll;
    updateControls();
  }

  function selectSession(id) {
    stream?.close();
    selected = id;
    snapshot = null;
    pending = null;
    connected = false;
    sessionStorage.setItem("5gc-agent-session", id || "");
    renderSessions();
    renderMessages();
    updateControls();
    if (!id) return;
    const current = new EventSource(
      `/api/agent/sessions/${encodeURIComponent(id)}/stream?instance=${encodeURIComponent(backend.instance)}`,
    );
    stream = current;
    current.onmessage = (event) => {
      if (stream !== current) return;
      const value = JSON.parse(event.data);
      if (value.sessionId !== selected) return;
      snapshot = value;
      connected = true;
      if (pending) {
        const progressed = [
          "initializing",
          "running",
          "waiting-for-input",
        ].includes(value.agentState);
        const answered = (snapshot.messages || []).some(
          (message) =>
            !pending.ids.has(message.ID) &&
            (message.Type === "error" ||
              (message.Source === "model" && message.Type === "text")),
        );
        if (progressed || answered) pending = null;
      }
      const session = sessions.find((item) => item.id === selected);
      if (session) session.state = value.agentState;
      renderSessions();
      renderMessages();
    };
    current.onerror = () => {
      if (stream !== current) return;
      connected = false;
      updateControls();
      $("#agent-status").textContent = "连接中断，正在同步；消息不会自动重发";
    };
  }

  async function sync() {
    if (syncing) return;
    syncing = true;
    try {
      const state = await api("state");
      const changed = backend && state.instance !== backend.instance;
      const hadSession = Boolean(selected);
      backend = state;
      $("#agent-model").textContent = state.model;
      $("#agent-cluster").textContent = state.cluster;
      if (changed || !state.running) {
        stream?.close();
        stream = null;
        connected = false;
        selected = null;
        snapshot = null;
        sessions = [];
        pending = null;
        renderMessages();
        if (changed && hadSession)
          alertMessage(
            "智能体服务已重启，原会话历史已清空，请选择或新建会话。",
          );
      }
      if (state.running) {
        const result = await api("sessions");
        sessions = result.sessions;
        if (!sessions.some((item) => item.id === selected)) {
          const saved = sessionStorage.getItem("5gc-agent-session");
          selectSession(
            sessions.find((item) => item.id === saved)?.id ||
              sessions[0]?.id ||
              null,
          );
        }
      }
      renderSessions();
      updateControls();
    } catch (error) {
      alertMessage(error.message);
      connected = false;
      updateControls();
    } finally {
      syncing = false;
    }
  }

  async function perform(action, fields = {}) {
    if (submitting) return;
    submitting = true;
    alertMessage();
    updateControls();
    try {
      const result = await api(action, {
        ...fields,
        instance: backend.instance,
        requestId: crypto.randomUUID(),
      });
      return result;
    } catch (error) {
      alertMessage(`${error.message} 可点击“同步连接”核对当前状态。`);
      throw error;
    } finally {
      submitting = false;
      updateControls();
    }
  }

  $("#agent-connect").addEventListener("click", async () => {
    if (submitting) return;
    submitting = true;
    alertMessage();
    updateControls();
    try {
      const previousInstance = backend?.instance;
      await api("start", {});
      // Reopen the same stream to resolve an uncertain response without resending it.
      stream?.close();
      stream = null;
      const previous = selected;
      await sync();
      if (
        previousInstance === backend?.instance &&
        previous &&
        sessions.some((item) => item.id === previous)
      )
        selectSession(previous);
    } catch (error) {
      alertMessage(error.message);
    } finally {
      submitting = false;
      updateControls();
    }
  });

  $("#agent-new").addEventListener("click", async () => {
    try {
      const result = await perform("create");
      if (!result) return;
      await sync();
      selectSession(result.id);
    } catch (_) {
      /* The request error is already shown next to the composer. */
    }
  });

  $("#agent-input").addEventListener("input", updateControls);
  $("#agent-input").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      if (!$("#agent-send").disabled) $("#agent-form").requestSubmit();
    }
  });
  $("#agent-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if ($("#agent-send").disabled) return;
    const text = $("#agent-input").value.trim();
    pending = {
      ids: new Set((snapshot?.messages || []).map((message) => message.ID)),
    };
    try {
      await perform("send", { session: selected, text });
      $("#agent-input").value = "";
    } catch (_) {
      /* Preserve the draft while the user synchronizes the original request. */
    }
    updateControls();
  });

  $("#agent-view").addEventListener("click", async (event) => {
    const sessionButton = event.target.closest("[data-agent-session]");
    if (sessionButton && !submitting)
      selectSession(sessionButton.dataset.agentSession);
    const example = event.target.closest("[data-agent-example]");
    if (example) {
      $("#agent-input").value = example.dataset.agentExample;
      $("#agent-input").focus();
      updateControls();
    }
    const choice = event.target.closest("[data-agent-choice]");
    if (choice && !choice.disabled) {
      pending = {
        ids: new Set((snapshot?.messages || []).map((message) => message.ID)),
      };
      try {
        await perform("choose", {
          session: selected,
          choice: Number(choice.dataset.agentChoice),
          messageId: choice.dataset.messageId,
        });
      } catch (_) {
        /* An uncertain approval is synchronized, never automatically repeated. */
      }
    }
  });

  function editSession(action) {
    const dialog = $("#agent-dialog");
    const id = selected;
    const nameInput = $("#agent-dialog-name");
    const deleting = action === "delete";
    $("#agent-dialog-title").textContent = deleting
      ? "删除当前会话"
      : "重命名会话";
    $("#agent-dialog-description").textContent = deleting
      ? "此操作删除本机智能体会话记录，确认后无法恢复。"
      : "输入一个便于查找的名称。";
    nameInput.hidden = deleting;
    nameInput.required = !deleting;
    nameInput.value = sessions.find((item) => item.id === id)?.name || "";
    dialog.returnValue = "cancel";
    dialog.onclose = async () => {
      if (dialog.returnValue !== "confirm") return;
      try {
        const fields = deleting
          ? { session: id }
          : { session: id, name: nameInput.value.trim() };
        await perform(action, fields);
        if (deleting && selected === id) selectSession(null);
        await sync();
      } catch (_) {
        /* Keep the current session available for review after a failure. */
      }
    };
    dialog.showModal();
  }
  $("#agent-rename").addEventListener("click", () => editSession("rename"));
  $("#agent-delete").addEventListener("click", () => editSession("delete"));
  sync();
  setInterval(sync, 8000);
})();

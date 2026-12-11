(() => {
  "use strict";

  const $ = (selector) => document.querySelector(selector);

  const stream = $("#stream");
  const input = $("#input");
  const form = $("#composer");
  const sendBtn = $("#send");
  const statusEl = $("#status");
  const stepReadout = $("#step-readout");
  let workspaceEl = $("#workspace");
  const maxStepsEl = $("#max-steps");
  const panel = $("#panel");
  const panelTitle = $("#panel-title");
  const panelBody = $("#panel-body");
  const clockEl = $("#clock");
  const pageLinksEl = $("#page-links");

  const DEFAULT_MAX_STEPS = 6;
  let history = [];
  let traceEvents = [];
  let lastRun = null;
  let busy = false;

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (char) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    })[char]);
  }

  function formatContent(text) {
    const parts = String(text ?? "").split(/```/);
    return parts.map((part, index) => {
      if (index % 2 === 1) {
        const code = part.replace(/^[A-Za-z0-9_+-]*\n/, "");
        return `<pre class="code"><code>${escapeHtml(code)}</code></pre>`;
      }
      return escapeHtml(part)
        .replace(/`([^`]+)`/g, "<code>$1</code>")
        .replace(/\n/g, "<br>");
    }).join("");
  }

  function now() {
    return new Date().toLocaleTimeString("zh-CN", { hour12: false });
  }

  function scrollToBottom() {
    requestAnimationFrame(() => {
      stream.scrollTop = stream.scrollHeight;
    });
  }

  function addMessage(kind, { who, content = "", meta = "", body = "" }) {
    const boot = stream.querySelector("#boot");
    if (boot) boot.remove();

    const symbols = {
      user: "❯",
      agent: "◆",
      tool: "⚙",
      boundary: "⛔",
      limit: "⏸",
      error: "✖",
    };

    const element = document.createElement("article");
    element.className = `msg ${kind}`;
    element.innerHTML = `
      <div class="gutter">${symbols[kind] || "·"}</div>
      <div class="body">
        <div class="who">${escapeHtml(who)}<span class="meta">${escapeHtml(meta)}</span></div>
        ${body || `<div class="content">${formatContent(content)}</div>`}
      </div>`;
    stream.appendChild(element);
    scrollToBottom();
  }

  function addToolEvent(event) {
    const args = JSON.stringify(event.args ?? {}, null, 2);
    const result = JSON.stringify(event.result ?? {}, null, 2);
    const summary = result.length > 220 ? `${result.slice(0, 220)}…` : result;
    const body = `
      <div class="args">args ${escapeHtml(args)}</div>
      <div class="summary">${escapeHtml(summary)}</div>
      <details>
        <summary>result · ${result.length} chars · click to expand</summary>
        <pre class="code">${escapeHtml(result)}</pre>
      </details>`;
    addMessage("tool", { who: `tool :: ${event.name}`, meta: now(), body });
  }

  function addBoundaryEvent(event) {
    const body = `
      <div class="content">${escapeHtml(event.reason || "路径越界")}</div>
      <div class="args">path: ${escapeHtml(event.path || "")}</div>
      <div class="args">root: ${escapeHtml(event.root || "")}</div>`;
    addMessage("boundary", {
      who: "boundary",
      meta: `:: ${event.source || "guard"}`,
      body,
    });
  }

  function renderEvent(event) {
    if (!event || typeof event !== "object") return;

    if (event.kind === "assistant") {
      addMessage("agent", {
        who: "agent",
        meta: event.final ? "[FINAL]" : "[tool request]",
        content: event.content,
      });
    } else if (event.kind === "tool") {
      addToolEvent(event);
    } else if (event.kind === "boundary") {
      addBoundaryEvent(event);
    } else if (event.kind === "limit") {
      addMessage("limit", {
        who: "limit",
        meta: now(),
        content: event.message || "已达步数上限",
      });
    } else if (event.kind === "error") {
      addMessage("error", {
        who: "error",
        meta: now(),
        content: event.message || "unknown error",
      });
    }
  }

  function setBusy(next) {
    busy = next;
    sendBtn.disabled = next;
    input.disabled = next;
    statusEl.textContent = next ? "● RUNNING" : "● ONLINE";
    statusEl.style.color = next ? "var(--amber)" : "var(--green)";
    if (!next) input.focus();
  }

  async function sendMessage(text) {
    if (busy || !text.trim()) return;

    setBusy(true);
    addMessage("user", { who: "you", meta: now(), content: text });
    traceEvents.push({ kind: "user", content: text });

    let failed = false;
    try {
      const response = await fetch("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          message: text,
          history,
          max_steps: Number(maxStepsEl.value) || DEFAULT_MAX_STEPS,
        }),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(data.error || `HTTP ${response.status}`);
      }

      history = Array.isArray(data.history) ? data.history : history;
      lastRun = {
        stopped_by: data.stopped_by || "final",
        steps: Number(data.steps) || 0,
        final: data.final || "",
      };
      for (const event of data.events || []) {
        traceEvents.push(event);
        renderEvent(event);
      }

      const steps = Number(data.steps) || 0;
      const limit = Number(maxStepsEl.value) || DEFAULT_MAX_STEPS;
      stepReadout.textContent = `STEP ${steps}/${limit} · ${lastRun.stopped_by}`;
    } catch (error) {
      failed = true;
      addMessage("error", {
        who: "system",
        meta: now(),
        content: `请求失败：${error.message}`,
      });
    } finally {
      setBusy(false);
      if (failed) {
        statusEl.textContent = "● ERROR";
        statusEl.style.color = "var(--red)";
      }
    }
  }

  function openPanel(title, text) {
    panelTitle.textContent = title;
    panelBody.textContent = text;
    panel.hidden = false;
  }

  function closePanel() {
    panel.hidden = true;
  }

  async function showTools() {
    try {
      const response = await fetch("/api/tools");
      const data = await response.json();
      const lines = (data.tools || []).map(
        (tool) =>
          `[${tool.name}]\n  ${tool.description || "(no description)"}\n  signature: ${tool.signature}`
      );
      openPanel("TOOLS // registry", lines.join("\n\n") || "(empty)");
      if (data.workspace) workspaceEl.textContent = data.workspace;
      if (data.max_steps) maxStepsEl.value = String(data.max_steps);
    } catch (error) {
      openPanel("TOOLS // error", String(error));
    }
  }

  function showTrace() {
    openPanel(
      "TRACE // conversation",
      JSON.stringify({ run: lastRun, history, events: traceEvents }, null, 2)
    );
  }

  function clearAll() {
    history = [];
    traceEvents = [];
    lastRun = null;
    stream.innerHTML = `
      <div class="boot" id="boot">
        <div><span class="ok">[ok]</span> session reset</div>
        <div class="dim">workspace: <span id="workspace">${escapeHtml(workspaceEl.textContent)}</span></div>
        <div class="dim">输入任务，Enter 发送。</div>
      </div>`;
    workspaceEl = $("#workspace");
    stepReadout.textContent = `STEP 0/${Number(maxStepsEl.value) || DEFAULT_MAX_STEPS}`;
    closePanel();
    input.focus();
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const text = input.value.trim();
    if (!text) return;
    input.value = "";
    sendMessage(text);
  });

  document.addEventListener("click", (event) => {
    const action = event.target?.dataset?.action;
    if (action === "trace") showTrace();
    else if (action === "tools") showTools();
    else if (action === "clear") clearAll();
    else if (action === "close-panel") closePanel();
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closePanel();
  });

  maxStepsEl.addEventListener("change", () => {
    if (!busy) {
      stepReadout.textContent = `STEP 0/${Number(maxStepsEl.value) || DEFAULT_MAX_STEPS}`;
    }
  });

  function tick() {
    clockEl.textContent = now();
  }

  setInterval(tick, 1000);
  tick();

  fetch("/api/plugins")
    .then((response) => response.json())
    .then((data) => {
      for (const page of data.pages || []) {
        if (page.path.startsWith("/api/")) continue;  // JSON 接口不做导航入口
        const link = document.createElement("a");
        link.href = page.path;
        link.target = "_blank";
        link.rel = "noopener";
        link.title = page.description || page.path;
        link.textContent = `[ ${page.path.replace(/^\//, "").toUpperCase()} ]`;
        pageLinksEl.appendChild(link);
      }
    })
    .catch(() => {});

  fetch("/api/tools")
    .then((response) => response.json())
    .then((data) => {
      if (data.workspace) workspaceEl.textContent = data.workspace;
      if (data.max_steps) maxStepsEl.value = String(data.max_steps);
    })
    .catch(() => {});
})();

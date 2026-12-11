# -*- coding: utf-8 -*-
"""插件8：LLM 对话窗口（TUI 风格）。

一个窗口，两种挂法，都走既有的 `/api/chat`，不新增任何协议：

    /chat                整页终端窗口（独立打开）
    /api/llm/assets.js   可嵌入组件：data-mount="#选择器" 内嵌进页面，不给选择器就是右下角浮窗

窗口里能直接问「谁掉线了」「最近 24h 有效磷趋势」「跑一次轮训」——因为内核已经挂了
probe_list / probe_window / patrol_now 这些工具，模型自己会调。

快捷指令会把当前选中的探针带上（页面通过 `window.__agentContext = {probe_id}` 告知），
所以点开 P3A-01 再点「这台怎么样」，问的就是 P3A-01。
"""

from __future__ import annotations

from typing import Tuple

from agent import page

__all__ = ["CHAT_PAGE", "WIDGET_JS", "_assets", "_chat_page"]


WIDGET_JS = r"""
(() => {
  "use strict";
  if (window.__agentLLMLoaded) return;
  window.__agentLLMLoaded = true;

  const script = document.currentScript;
  const full = (script && script.dataset.mode === "full") || location.pathname === "/chat";

  const CSS = `
  .llm-win { position:fixed; right:16px; bottom:16px; width:430px; height:330px; z-index:60;
    display:flex; flex-direction:column; background:#080c0a; color:#d6e2d9;
    border:1px solid #2a3a33; border-radius:6px; box-shadow:0 10px 30px rgba(0,0,0,.55);
    font:12px/1.55 "JetBrains Mono","Cascadia Code",Consolas,"Noto Sans Mono CJK SC",monospace; }
  .llm-win.full { position:fixed; inset:18px; width:auto; height:auto; }
  .llm-win.inline { position:static; right:auto; bottom:auto; width:100%; height:100%;
    border:none; border-radius:0; box-shadow:none; }
  .llm-win.inline .llm-log { min-height:0; }
  .llm-win.collapsed { display:none; }
  .llm-head { display:flex; align-items:center; gap:8px; padding:4px 8px; cursor:default;
    border-bottom:1px solid #1c2724; color:#4ec9b0; letter-spacing:.08em; }
  .llm-head .title { flex:1; }
  .llm-head .chip { color:#6f7f75; font-size:11px; }
  .llm-head button { background:none; border:1px solid #24322c; color:#6f7f75; cursor:pointer;
    border-radius:3px; padding:0 6px; font:inherit; line-height:16px; }
  .llm-head button:hover { color:#4ec9b0; border-color:#4ec9b0; }
  .llm-log { flex:1; overflow:auto; padding:8px 10px; }
  .llm-log .line { white-space:pre-wrap; word-break:break-word; margin:2px 0; }
  .llm-log .who { color:#4ec9b0; }
  .llm-log .tool { color:#d7ba7d; }
  .llm-log .err { color:#e06c75; }
  .llm-log .dim { color:#6f7f75; }
  .llm-quick { display:flex; flex-wrap:wrap; gap:6px; padding:0 10px 6px; }
  .llm-quick button { background:#101715; color:#9fb3aa; border:1px solid #24322c;
    border-radius:3px; padding:1px 7px; font:inherit; font-size:11px; cursor:pointer; }
  .llm-quick button:hover { color:#4ec9b0; border-color:#4ec9b0; }
  .llm-form { display:flex; gap:6px; padding:6px 10px 8px; border-top:1px solid #1c2724; }
  .llm-form span { color:#4ec9b0; }
  .llm-form input { flex:1; background:transparent; border:none; outline:none; color:#d6e2d9; font:inherit; }
  .llm-form input::placeholder { color:#4a5a53; }
  .llm-form .send { background:#101715; border:1px solid #24322c; color:#9fb3aa;
    border-radius:3px; padding:0 8px; font:inherit; cursor:pointer; }
  .llm-form .send:hover { color:#4ec9b0; border-color:#4ec9b0; }
  .llm-tab { position:fixed; right:16px; bottom:16px; z-index:60; display:none;
    background:#0b100d; border:1px solid #2a3a33; border-radius:6px; color:#4ec9b0;
    padding:4px 10px; font:12px "JetBrains Mono",Consolas,monospace; cursor:pointer; }
  .llm-tab.show { display:block; }
  `;

  function injectStyle() {
    if (document.getElementById("llm-style")) return;
    const style = document.createElement("style");
    style.id = "llm-style";
    style.textContent = CSS;
    document.head.appendChild(style);
  }

  function esc(text) {
    return String(text ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    })[c]);
  }

  function contextLabel() {
    const ctx = window.__agentContext || {};
    return ctx.probe_id ? `探针 ${ctx.probe_id}` : "";
  }

  function build() {
    const win = document.createElement("section");
    win.className = "llm-win" + (full ? " full" : "");
    win.innerHTML = `
      <div class="llm-head">
        <span class="title">◆ LLM // 农业专家</span>
        <span class="chip" data-ctx></span>
        <button type="button" data-act="clear" title="清空对话">clear</button>
        <button type="button" data-act="toggle" title="折叠 (Esc)">−</button>
      </div>
      <div class="llm-log" data-log></div>
      <div class="llm-quick" data-quick>
        <button type="button" data-q="现在哪几台探针掉线或者心跳超时了？">谁掉线了</button>
        <button type="button" data-q="PROBE 最近 24 小时的读数趋势怎么样？">24h 趋势</button>
        <button type="button" data-q="跑一次轮训，把报警和未配对的探针列出来。">跑轮训</button>
      </div>
      <form class="llm-form" data-form>
        <span>❯</span>
        <input data-input placeholder="问点什么，Enter 发送，Esc 折叠" autocomplete="off">
        <button class="send" type="submit">RUN ⏎</button>
      </form>`;
    return win;
  }

  injectStyle();
  const win = build();

  const mountSelector = script && script.dataset.mount;
  const mount = mountSelector ? document.querySelector(mountSelector) : null;
  const inline = Boolean(mount);

  const tab = document.createElement("button");
  tab.type = "button";
  tab.className = "llm-tab";
  tab.textContent = "◆ LLM";

  if (inline) {
    win.classList.add("inline");
    mount.appendChild(win);
  } else {
    document.body.appendChild(win);
    document.body.appendChild(tab);
  }

  const log = win.querySelector("[data-log]");
  const form = win.querySelector("[data-form]");
  const input = win.querySelector("[data-input]");
  const chip = win.querySelector("[data-ctx]");
  const quick = win.querySelector("[data-quick]");
  let history = [];
  let busy = false;

  function append(kind, text) {
    const line = document.createElement("div");
    line.className = "line " + kind;
    line.innerHTML = text;
    log.appendChild(line);
    log.scrollTop = log.scrollHeight;
  }

  function banner() {
    append("dim", "─── agri agent · /api/chat ───");
    append("dim", "可以问：谁掉线了 / 最近 24h 趋势 / 跑一次轮训");
  }

  function refreshChip() {
    const label = contextLabel();
    chip.textContent = label ? `[${label}]` : "";
    chip.style.display = label ? "" : "none";
  }

  function toggle(force) {
    if (inline) { input.focus(); return; }   // 内嵌模式不折叠
    const collapsed = force !== undefined ? force : !win.classList.contains("collapsed");
    win.classList.toggle("collapsed", collapsed);
    tab.classList.toggle("show", collapsed);
    if (!collapsed) input.focus();
  }

  async function send(text) {
    if (busy || !text.trim()) return;
    busy = true;
    append("who", `❯ ${esc(text)}`);
    input.value = "";
    const typing = document.createElement("div");
    typing.className = "line dim";
    typing.textContent = "… thinking";
    log.appendChild(typing);
    log.scrollTop = log.scrollHeight;

    try {
      const response = await fetch("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: text, history, max_steps: 8, context: window.__agentContext || {} }),
      });
      const data = await response.json();
      typing.remove();
      if (data.error) { append("err", `✖ ${esc(data.error)}`); return; }
      history = data.history || history;

      for (const event of data.events || []) {
        if (event.kind === "tool") {
          const args = JSON.stringify(event.args ?? {});
          const head = `<span class="tool">⚙ ${esc(event.name)}</span> <span class="dim">${esc(args.length > 90 ? args.slice(0, 90) + "…" : args)}</span>`;
          append("line tool", head);
        } else if (event.kind === "boundary") {
          append("err", `⛔ ${esc(event.reason || "blocked")}`);
        } else if (event.kind === "limit") {
          append("dim", `⏸ ${esc(event.message || "达到步数上限")}`);
        } else if (event.kind === "error") {
          append("err", `✖ ${esc(event.message || "")}`);
        } else if (event.kind === "assistant" && event.final) {
          append("line", `◆ ${esc(event.content)}`);
        }
      }
      append("dim", `── ${data.steps} 步 · ${data.stopped_by} ──`);
      refreshChip();
    } catch (error) {
      typing.remove();
      append("err", `✖ ${esc(error)}`);
    } finally {
      busy = false;
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    send(input.value);
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Escape") toggle(true);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !win.classList.contains("collapsed") && !full) toggle(true);
  });

  win.addEventListener("click", (event) => {
    const act = event.target?.dataset?.act;
    if (act === "toggle") toggle();
    if (act === "clear") {
      history = [];
      log.innerHTML = "";
      banner();
    }
    const question = event.target?.dataset?.q;
    if (question) {
      const ctx = window.__agentContext || {};
      const probe = ctx.probe_id || "P3A-01";
      send(question.replace(/PROBE/g, probe));
    }
  });
  tab.addEventListener("click", () => toggle(false));

  window.AgentLLM = {
    open: () => toggle(false),
    close: () => toggle(true),
    ask: (text) => { toggle(false); send(text); },
    setContext: (ctx) => { window.__agentContext = ctx || {}; refreshChip(); },
    mount: (selector) => {
      const target = typeof selector === "string" ? document.querySelector(selector) : selector;
      if (target) { win.classList.add("inline"); target.appendChild(win); }
      return win;
    },
  };

  banner();
  refreshChip();
  if (full || inline) input.focus();
  else toggle(true);   // 浮窗默认收起成右下角小标签
})();
"""


CHAT_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LLM // 农业专家</title>
</head>
<body style="margin:0;background:#060a08">
<script src="/api/llm/assets.js" data-mode="full"></script>
</body>
</html>
"""


@page("/api/llm/assets.js", description="可嵌入的 LLM 终端窗口组件")
def _assets(request) -> Tuple[str, bytes]:
    """LLM 终端窗口：整页用 /chat，嵌入用这个脚本。"""
    return "application/javascript; charset=utf-8", WIDGET_JS.encode("utf-8")


@page("/chat", description="LLM 对话窗口（TUI 整页）")
def _chat_page(request) -> Tuple[str, bytes]:
    """整页 LLM 终端窗口。"""
    return "text/html; charset=utf-8", CHAT_PAGE.encode("utf-8")

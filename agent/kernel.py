# -*- coding: utf-8 -*-
"""内核：五步骨架的唯一执行器（请求 → 解析 → 校验 → 回填 → 停止）。

内核不认识任何具体插件，只认识 contracts 里的五类接口，所以：
    换模型  = 换 Provider 插件
    加工具  = 多一个 @tool
    加防护  = 多一个 Middleware
    换界面  = 换 UIPlugin
内核本身一行都不用改。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .contracts import Event, Memory, RunContext, TurnResult
from .protocol import bind_arguments, parse_tool_calls
from .registry import Registry, registry as default_registry

__all__ = ["Kernel", "SYSTEM_PROMPT"]

SYSTEM_PROMPT = """
You are a helpful coding assistant whose goal is to help complete coding tasks.
You have access to a series of tools you can execute. Here are the tools you have access to:

{tool_list_str}

When you want to use a tool reply with exactly one line in the format: 'tool: TOOL_NAME({{JSON_ARGS}})' and nothing else.
Use compact single-line JSON with double quotes. After receiving a tool_result(...) message, continue the task.
If no tool is needed, respond normally.
"""


class Kernel:
    """装配好的插件集合 + 一轮一轮地跑五步骨架。"""

    def __init__(
        self,
        registry: Optional[Registry] = None,
        *,
        max_steps: int = 6,
        system_prompt: str = SYSTEM_PROMPT,
        workspace: Optional[Path] = None,
    ) -> None:
        self.registry = registry or default_registry
        self.max_steps = max_steps
        self.system_prompt = system_prompt
        self.workspace = workspace

    # -- 对外接口 ------------------------------------------------------------
    def run_turn(
        self,
        user_text: str,
        history: Optional[Sequence[Dict[str, str]]] = None,
        *,
        max_steps: Optional[int] = None,
    ) -> TurnResult:
        """跑完一轮：要么拿到最终答复，要么被中间件拦下，要么撞上步数上限。"""
        steps_limit = max_steps or self.max_steps
        ctx = RunContext(
            workspace=self.workspace or Path.cwd().resolve(),
            max_steps=steps_limit,
        )
        memory: Memory = self.registry.memory
        conversation = memory.prepare(history, self.registry.system_prompt(self.system_prompt))

        # 输入层：越界路径这类问题不调模型，直接出拦截事件
        text = user_text
        for mw in self.registry.middlewares:
            text = mw.before_input(text, ctx)
            if text is None:
                return TurnResult(ctx.events, conversation, 0, "", "boundary")

        memory.append(conversation, "user", text)
        ctx.events.append(Event.user(text))

        final_text, steps, hit_limit = "", 0, False

        while steps < steps_limit:
            steps += 1
            ctx.step = steps

            raw = self._request(conversation, ctx)
            if raw is None:  # 请求失败，错误事件已经写进 ctx
                return TurnResult(ctx.events, conversation, steps, "", "error")

            memory.append(conversation, "assistant", raw)
            calls = parse_tool_calls(raw)

            if not calls:
                ctx.events.append(Event.assistant(raw, final=True))
                final_text = raw
                break

            ctx.events.append(Event.assistant(raw, final=False))
            for name, args in calls:
                marker = len(ctx.events)
                result = self._dispatch(name, args, ctx)
                if len(ctx.events) == marker:  # 没被中间件拦下才记一条工具事件
                    ctx.events.append(Event.tool(name, args, result))
                memory.append(
                    conversation,
                    "user",
                    f"tool_result({json.dumps(result, ensure_ascii=False)})",
                )
        else:
            hit_limit = True

        if hit_limit:
            ctx.events.append(Event.limit(self._limit_message(ctx)))
            return TurnResult(ctx.events, conversation, steps, "", "limit")

        return TurnResult(ctx.events, conversation, steps, final_text, "final")

    # -- 五步里的两个动作 ----------------------------------------------------
    def _request(
        self, conversation: List[Dict[str, str]], ctx: RunContext
    ) -> Optional[str]:
        messages: List[Dict[str, str]] = conversation
        for mw in self.registry.middlewares:
            messages = mw.before_model_call(messages, ctx)

        try:
            raw = self.registry.provider.complete(messages) or ""
        except Exception as exc:  # 网络/鉴权失败也要变成一条可显示的事件
            ctx.events.append(Event.error(f"{type(exc).__name__}: {exc}"))
            return None

        for mw in self.registry.middlewares:
            raw = mw.after_model_call(raw, ctx)
        return raw

    def _dispatch(self, name: str, args: Any, ctx: RunContext) -> Dict[str, Any]:
        """校验 + 执行 + 回填前改写；被中间件拦下时只返回 error 给模型。"""
        for mw in self.registry.middlewares:
            blocked = mw.before_tool(name, args, ctx)
            if blocked is not None:
                ctx.events.append(Event.boundary(blocked))
                return {"error": blocked.get("reason") or "blocked by middleware"}

        spec = self.registry.tool(name)
        if spec is None:
            return {"error": f"unknown tool: {name}"}
        if not isinstance(args, dict):
            return {"error": "invalid args"}

        try:
            result: Dict[str, Any] = spec.func(**bind_arguments(spec, args))
        except Exception as exc:
            result = {"error": f"{type(exc).__name__}: {exc}"}

        for mw in self.registry.middlewares:
            result = mw.after_tool(name, args, result, ctx)
        return result

    def _limit_message(self, ctx: RunContext) -> str:
        message = f"已达步数上限（{ctx.max_steps} 步），已停止。"
        for mw in self.registry.middlewares:
            custom = mw.on_step_limit(ctx)
            if custom is not None:
                message = str(custom.get("message") or message)
        return message

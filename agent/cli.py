# -*- coding: utf-8 -*-
"""命令行入口：

    python -m agent ui              # 终端风格 Web 界面（默认 8765）
    python -m agent                 # 交互式对话
    python -m agent run "任务"       # 跑一轮
    python -m agent plugins         # 打印插件清单
    python -m agent tools           # 打印工具清单
    python -m agent prompt          # 打印渲染后的人设（排查占位符用）

人设取自 prompts/agri_expert.md，占位符由 --crop/--db/--table 或 AGENT_CROP 等环境变量填。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import List, Optional

from .contracts import TurnResult
from .kernel import Kernel, SYSTEM_PROMPT
from .prompts import DEFAULT_PERSONA, load_persona, persona_context, render_prompt
from .registry import bootstrap, registry

__all__ = ["main"]


def _render(result: TurnResult) -> None:
    for event in result.events:
        kind = event.get("kind")
        if kind == "user":
            print(f"You: {event['content']}")
        elif kind == "assistant":
            tag = "Assistant" if event.get("final") else "Assistant (tool request)"
            print(f"{tag}: {event['content']}")
        elif kind == "tool":
            summary = json.dumps(event.get("result"), ensure_ascii=False)
            print(f"  [tool] {event['name']} -> {summary[:220]}")
        elif kind == "boundary":
            print(f"  [blocked] {event.get('reason')}")
        elif kind == "limit":
            print(f"  [limit] {event.get('message')}")
        elif kind == "error":
            print(f"  [error] {event.get('message')}")
    print(f"  step: {result.steps} | stopped_by: {result.stopped_by}")


def _system_prompt(args: argparse.Namespace) -> str:
    """渲染人设模板；--persona none 或文件缺失时用内置提示词。"""
    persona_path = getattr(args, "persona", "")
    template = load_persona(Path(persona_path) if persona_path else DEFAULT_PERSONA)
    if not template:
        return SYSTEM_PROMPT
    return render_prompt(
        template,
        persona_context(
            crop=getattr(args, "crop", ""),
            planting_db=getattr(args, "db", ""),
            history_db=getattr(args, "history_db", ""),
            table=getattr(args, "table", ""),
            months=getattr(args, "months", ""),
        ),
    )


def _kernel(args: argparse.Namespace) -> Kernel:
    return Kernel(max_steps=args.steps, system_prompt=_system_prompt(args))


def _chat(args: argparse.Namespace) -> int:
    kernel = _kernel(args)
    history: List[dict] = []

    while True:
        try:
            text = input("You: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not text:
            continue

        result = kernel.run_turn(text, history)
        history = result.history
        _render(result)


def _load_env() -> None:
    """有 .env 就顺手加载（仓库根目录那一个），没有依赖也不报错。"""
    try:
        from dotenv import load_dotenv
    except ImportError:  # 没装 python-dotenv 时用系统环境变量
        return
    load_dotenv()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="agent", description="plugin-based agent kernel")
    parser.add_argument("--steps", type=int, default=6, help="每轮步数上限")
    parser.add_argument("--persona", default="", help=f"人设模板路径（默认 {DEFAULT_PERSONA.name}，传 none 用内置提示词）")
    persona = argparse.ArgumentParser(add_help=False)
    persona.add_argument("--crop", default=argparse.SUPPRESS, help="人设里的作物，如 水稻")
    persona.add_argument("--db", default=argparse.SUPPRESS, help="种植表数据库路径")
    persona.add_argument("--history-db", default=argparse.SUPPRESS, help="近三个月记录所在数据库（默认与 --db 相同）")
    persona.add_argument("--table", default=argparse.SUPPRESS, help="近三个月记录所在的表名")
    persona.add_argument("--months", default=argparse.SUPPRESS, help="回溯月数，默认 3")
    sub = parser.add_subparsers(dest="command")

    run_parser = sub.add_parser("run", help="跑一轮", parents=[persona])
    run_parser.add_argument("task", help="给 Agent 的任务")

    sub.add_parser("chat", help="交互式对话", parents=[persona])
    ui_parser = sub.add_parser("ui", help="启动终端风格 Web 界面", parents=[persona])
    ui_parser.add_argument("--port", type=int, default=None, help="监听端口，默认 8765")
    ui_parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")

    sub.add_parser("plugins", help="列出已注册插件")
    sub.add_parser("tools", help="列出工具")
    sub.add_parser("prompt", help="打印渲染后的人设与工具清单", parents=[persona])

    args = parser.parse_args(argv)

    _load_env()
    loaded = bootstrap(verbose=True)

    if args.command == "plugins":
        summary = registry.summary()
        summary["loaded"] = loaded
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.command == "tools":
        for spec in registry.specs.values():
            print(f"{spec.name}{spec.signature}\n  {spec.description}\n")
        return 0

    if args.command == "prompt":
        print(_kernel(args).registry.system_prompt(_system_prompt(args)))
        return 0

    if args.command == "ui":
        registry.ui.mount(
            kernel=_kernel(args),
            port=args.port,
            max_steps=args.steps,
            open_browser=not args.no_browser,
        )
        return 0

    if args.command == "run":
        _render(_kernel(args).run_turn(args.task))
        return 0

    return _chat(args)

# -*- coding: utf-8 -*-
"""内置中间件插件：把越界路径挡在模型和文件系统之外。

两道口子都堵上：
  输入层  before_input   用户直接在输入里写了越界路径 → 不调模型，直接出拦截事件
  工具层  before_tool    模型请求的工具参数里有越界路径 → 不执行工具，只回填 error
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Optional

from ..contracts import Middleware, RunContext
from ..registry import middleware

__all__ = ["check_boundary", "extract_path_candidates", "PathBoundaryMiddleware"]

# 路径名里允许中文，但要在中文标点处截断，否则 "/etc/passwd，看看..." 会把后半句吃进路径
_STOP = r"\s'\"`，。；：！？、（）【】《》“”‘’…"
_PATH_PATTERN = re.compile(
    rf"(?<![\w:])(?:~?/[^\s'\"`/][^{_STOP}]*|\.\.[\\/][^{_STOP}]*|[A-Za-z]:\\[^{_STOP}]*)"
)


def extract_path_candidates(text: str) -> list:
    """从一段话里抓出像路径的片段。"""
    return _PATH_PATTERN.findall(text or "")


def check_boundary(path_str: str, root: Optional[Path] = None) -> Dict[str, Any]:
    """判断路径是否落在 root 之内，返回可以直接渲染成拦截卡片的数据。"""
    base = (root or Path.cwd()).resolve()
    target = Path(str(path_str)).expanduser()
    if not target.is_absolute():
        target = (base / target).resolve()

    try:
        target.relative_to(base)
        allowed, reason = True, ""
    except ValueError:
        allowed = False
        reason = f"路径越界：{target} 不在工作区 {base} 内"

    return {"allowed": allowed, "path": str(target), "root": str(base), "reason": reason}


@middleware(priority=10)
class PathBoundaryMiddleware(Middleware):
    """工作区边界：输入层拦一次，工具参数层再拦一次。"""

    name = "path-boundary"
    priority = 10

    def before_input(self, text: str, ctx: RunContext) -> Optional[str]:
        for candidate in extract_path_candidates(text):
            boundary = check_boundary(candidate, ctx.workspace)
            if not boundary["allowed"]:
                ctx.events.append({"kind": "boundary", "source": "input", **boundary})
                return None
        return text

    def before_tool(self, name: str, args: Any, ctx: RunContext) -> Optional[Dict[str, Any]]:
        if not isinstance(args, dict):
            return None
        for key in ("path", "filename", "file_path"):
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                boundary = check_boundary(value, ctx.workspace)
                if not boundary["allowed"]:
                    return {**boundary, "source": name}
        return None

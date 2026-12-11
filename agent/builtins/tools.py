# -*- coding: utf-8 -*-
"""内置工具插件：读文件 / 列目录 / 编辑文件。

三个工具的返回值统一是 dict，内核会 json.dumps 后作为 tool_result(...) 回填给模型。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from ..registry import tool

__all__ = ["resolve_path", "read_file", "list_files", "edit_file"]


def resolve_path(path_str: str) -> Path:
    """展开 ~ 并转成绝对路径：模型给的相对路径按当前工作目录解析。"""
    path = Path(str(path_str)).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    return path


@tool("read_file")
def read_file(filename: str) -> Dict[str, Any]:
    """Gets the full content of a file provided by the user."""
    file_path = resolve_path(filename)
    return {"file_path": str(file_path), "content": file_path.read_text(encoding="utf-8")}


@tool("list_files")
def list_files(path: str = ".") -> Dict[str, Any]:
    """Lists the files in a directory provided by the user."""
    dir_path = resolve_path(path)
    files = [
        {"filename": item.name, "type": "file" if item.is_file() else "dir"}
        for item in sorted(dir_path.iterdir(), key=lambda p: p.name)
    ]
    return {"path": str(dir_path), "files": files}


@tool("edit_file")
def edit_file(path: str, old_str: str, new_str: str = "") -> Dict[str, Any]:
    """Replaces first occurrence of old_str with new_str; if old_str is empty, creates the file."""
    file_path = resolve_path(path)

    if old_str == "":
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(new_str, encoding="utf-8")
        return {"file_path": str(file_path), "action": "created_file"}

    content = file_path.read_text(encoding="utf-8")
    if old_str not in content:
        return {"file_path": str(file_path), "action": "old_str not found"}

    file_path.write_text(content.replace(old_str, new_str, 1), encoding="utf-8")
    return {"file_path": str(file_path), "action": "edited"}

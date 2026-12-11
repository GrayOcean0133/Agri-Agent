# -*- coding: utf-8 -*-
"""插件注册表、装饰器与目录扫描。

写一个插件只需要一行装饰器：

    from agent import tool, middleware, Middleware

    @tool("read_file")
    def read_file(filename: str) -> dict:
        \"\"\"Read a file.\"\"\"
        ...

    @middleware(priority=10)
    class Audit(Middleware):
        name = "audit"
        def after_tool(self, name, args, result, ctx):
            ...

外部插件放进 `plugins/` 目录（或环境变量 AGENT_PLUGIN_PATH 指定的目录），
启动时按文件名顺序 import，装饰器在导入过程中完成注册。
"""

from __future__ import annotations

import importlib.util
import inspect
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .contracts import (
    Memory,
    Middleware,
    PluginError,
    Provider,
    ToolSpec,
    UIPlugin,
    schema_from_signature,
)

__all__ = [
    "Registry",
    "Page",
    "Request",
    "registry",
    "tool",
    "provider",
    "memory",
    "ui",
    "middleware",
    "page",
    "load_plugin_dir",
    "load_plugins",
    "plugin_dirs",
    "bootstrap",
]


@dataclass(frozen=True)
class Request:
    """一次页面请求：GET 只看 query，POST 额外有 body（JSON 表单都行）。"""

    method: str
    path: str
    query: str = ""
    body: bytes = b""


@dataclass(frozen=True)
class Page:
    """界面页面扩展点：插件贡献的路由，由 UIPlugin 决定要不要挂出来。

    handler 收到 Request，返回 (content_type, body)；methods 里没写的方法返回 405。
    HTTP 界面按 path 精确匹配，所以插件可以同时挂页面、自己的 JSON 接口和管理动作。
    """

    path: str
    handler: Callable[[Request], Tuple[str, bytes]]
    description: str = ""
    methods: Tuple[str, ...] = ("GET",)

PLUGIN_PATH_ENV = "AGENT_PLUGIN_PATH"
DEFAULT_PLUGIN_DIR = "plugins"


def _origin() -> str:
    """插件来自哪个文件：跳过本模块内部的包装帧。"""
    this_file = Path(__file__).name
    for frame in inspect.stack()[1:]:
        name = Path(frame.filename).name
        if name != this_file:
            return name
    return this_file


class Registry:
    """五类插件的登记处；同名重复注册直接报错，不静默覆盖。"""

    def __init__(self) -> None:
        self.tools: Dict[str, Callable[..., Dict[str, Any]]] = {}
        self.specs: Dict[str, ToolSpec] = {}
        self.middlewares: List[Middleware] = []
        self.pages: Dict[str, Page] = {}
        self.sources: Dict[str, str] = {}
        self._provider: Optional[Provider] = None
        self._memory: Optional[Memory] = None
        self._ui: Optional[UIPlugin] = None

    # -- 内部 ---------------------------------------------------------------
    def _claim(self, kind: str, name: str, replace: bool) -> None:
        key = f"{kind}:{name}"
        if key in self.sources and not replace:
            raise PluginError(f"{kind} 插件 {name!r} 已由 {self.sources[key]} 注册")
        self.sources[key] = _origin()

    # -- 注册 ---------------------------------------------------------------
    def register_tool(self, spec: ToolSpec, replace: bool = False) -> ToolSpec:
        self._claim("tool", spec.name, replace)
        self.tools[spec.name] = spec.func
        self.specs[spec.name] = spec
        return spec

    def register_middleware(self, instance: Middleware, replace: bool = False) -> Middleware:
        if not isinstance(instance, Middleware):
            raise PluginError(f"{type(instance).__name__} 不是 Middleware 的子类")
        self._claim("middleware", instance.name, replace)
        self.middlewares = [m for m in self.middlewares if m.name != instance.name]
        self.middlewares.append(instance)
        self.middlewares.sort(key=lambda m: (m.priority, m.name))
        return instance

    def register_provider(self, instance: Provider, replace: bool = False) -> Provider:
        if not isinstance(instance, Provider):
            raise PluginError(f"{type(instance).__name__} 不是 Provider 的子类")
        self._claim("provider", instance.name, replace)
        self._provider = instance
        return instance

    def register_memory(self, instance: Memory, replace: bool = False) -> Memory:
        if not isinstance(instance, Memory):
            raise PluginError(f"{type(instance).__name__} 不是 Memory 的子类")
        self._claim("memory", instance.name, replace)
        self._memory = instance
        return instance

    def register_ui(self, instance: UIPlugin, replace: bool = False) -> UIPlugin:
        if not isinstance(instance, UIPlugin):
            raise PluginError(f"{type(instance).__name__} 不是 UIPlugin 的子类")
        self._claim("ui", instance.name, replace)
        self._ui = instance
        return instance

    def register_page(self, page: Page, replace: bool = False) -> Page:
        if not page.path.startswith("/"):
            raise PluginError(f"页面路径必须以 / 开头：{page.path!r}")
        if not page.methods:
            raise PluginError(f"页面 {page.path!r} 没声明可用的方法（GET/POST）")
        self._claim("page", page.path, replace)
        self.pages[page.path] = page
        return page

    # -- 解析 ---------------------------------------------------------------
    @property
    def provider(self) -> Provider:
        if self._provider is None:
            raise PluginError("没有注册模型接口插件（Provider）")
        return self._provider

    @property
    def memory(self) -> Memory:
        if self._memory is None:
            raise PluginError("没有注册记忆插件（Memory）")
        return self._memory

    @property
    def ui(self) -> UIPlugin:
        if self._ui is None:
            raise PluginError("没有注册界面插件（UIPlugin）")
        return self._ui

    def tool(self, name: str) -> Optional[ToolSpec]:
        return self.specs.get(name)

    def page(self, path: str) -> Optional[Page]:
        return self.pages.get(path)

    def tool_names(self) -> List[str]:
        return list(self.tools)

    def system_prompt(self, template: str, **_extra: Any) -> str:
        """把注册表里的工具拼进 system prompt 的 {tool_list_str} 占位。

        用替换而不是 str.format：人设模板里允许出现 JSON 示例等花括号。
        """
        blocks = ""
        for spec in self.specs.values():
            blocks += "TOOL\n===" + spec.as_prompt_block() + "\n" + "=" * 15 + "\n"
        if "{tool_list_str}" in template:
            return template.replace("{tool_list_str}", blocks)
        return template.rstrip() + "\n\n" + blocks

    def summary(self) -> Dict[str, Any]:
        return {
            "tools": [spec.payload() for spec in self.specs.values()],
            "provider": None if self._provider is None else self._provider.name,
            "memory": None if self._memory is None else self._memory.name,
            "middlewares": [{"name": m.name, "priority": m.priority} for m in self.middlewares],
            "ui": None if self._ui is None else self._ui.name,
            "pages": [
                {"path": page.path, "description": page.description}
                for page in self.pages.values()
            ],
            "sources": dict(self.sources),
        }


registry = Registry()


# -- 装饰器 -----------------------------------------------------------------
def tool(
    name: Optional[str] = None,
    *,
    description: str = "",
    parameters: Optional[Dict[str, Any]] = None,
    replace: bool = False,
) -> Callable[[Callable[..., Dict[str, Any]]], Callable[..., Dict[str, Any]]]:
    """注册工具；名字默认取函数名，描述默认取 docstring，参数默认按签名生成。"""

    def decorator(func: Callable[..., Dict[str, Any]]) -> Callable[..., Dict[str, Any]]:
        registry.register_tool(
            ToolSpec(
                name=name or func.__name__,
                func=func,
                description=(description or (func.__doc__ or "")).strip(),
                parameters=parameters or schema_from_signature(func),
            ),
            replace=replace,
        )
        return func

    return decorator


def _install(register: Callable[..., Any], target: Any, name: str, replace: bool) -> Any:
    instance = target() if inspect.isclass(target) else target
    if name:
        instance.name = name
    register(instance, replace=replace)
    return target


def provider(name: str = "", cls: Any = None, *, replace: bool = False):
    """注册模型接口插件；累加器写法 `@provider` 或 `@provider("openai")` 都支持。"""

    def decorator(target: Any) -> Any:
        return _install(registry.register_provider, target, name, replace)

    return decorator if cls is None else decorator(cls)


def memory(name: str = "", cls: Any = None, *, replace: bool = False):
    def decorator(target: Any) -> Any:
        return _install(registry.register_memory, target, name, replace)

    return decorator if cls is None else decorator(cls)


def ui(name: str = "", cls: Any = None, *, replace: bool = False):
    def decorator(target: Any) -> Any:
        return _install(registry.register_ui, target, name, replace)

    return decorator if cls is None else decorator(cls)


def page(
    path: str,
    *,
    description: str = "",
    methods: Tuple[str, ...] = ("GET",),
    replace: bool = False,
):
    """注册一个页面（插件自带的界面、JSON 接口或管理动作）。

        @page("/nutrients", description="养分可视化")
        def nutrients(request: Request) -> tuple[str, bytes]:
            return "text/html; charset=utf-8", html.encode("utf-8")

        @page("/api/x", methods=("GET", "POST"))
        def api(request: Request) -> tuple[str, bytes]:
            ...
    """

    def decorator(handler: Callable[[Request], Tuple[str, bytes]]) -> Callable[[Request], Tuple[str, bytes]]:
        registry.register_page(
            Page(
                path=path,
                handler=handler,
                description=(description or (handler.__doc__ or "")).strip(),
                methods=tuple(method.upper() for method in methods),
            ),
            replace=replace,
        )
        return handler

    return decorator


def middleware(cls: Any = None, *, priority: Optional[int] = None, replace: bool = False):
    """注册中间件；priority 越小越先执行。"""

    def decorator(target: Any) -> Any:
        instance = target() if inspect.isclass(target) else target
        if priority is not None:
            instance.priority = priority
        registry.register_middleware(instance, replace=replace)
        return target

    return decorator if cls is None else decorator(cls)


# -- 目录扫描 ---------------------------------------------------------------
def load_plugin_dir(directory: Path) -> List[str]:
    """导入目录下所有 *.py（文件名以 _ 开头的跳过）。"""
    directory = Path(directory).expanduser().resolve()
    if not directory.is_dir():
        return []

    loaded: List[str] = []
    for path in sorted(directory.glob("*.py")):
        if path.name.startswith("_"):
            continue

        module_name = f"agent_plugin_{path.stem}"
        if module_name in sys.modules:
            loaded.append(path.stem)
            continue

        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise PluginError(f"无法加载插件：{path}")

        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            sys.modules.pop(module_name, None)
            raise PluginError(f"插件 {path.name} 导入失败：{type(exc).__name__}: {exc}") from exc
        loaded.append(path.stem)

    return loaded


def plugin_dirs(extra: Optional[Iterable[Path]] = None) -> List[Path]:
    """插件目录候选：显式传入 > AGENT_PLUGIN_PATH > 当前目录 plugins/。"""
    candidates: List[Path] = []
    if extra:
        candidates.extend(Path(p) for p in extra)

    env = os.environ.get(PLUGIN_PATH_ENV)
    if env:
        candidates.extend(Path(p) for p in env.split(os.pathsep) if p.strip())

    candidates.append(Path.cwd() / DEFAULT_PLUGIN_DIR)

    seen, unique = set(), []
    for candidate in candidates:
        resolved = candidate.expanduser().resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(resolved)
    return unique


def load_plugins(dirs: Optional[Iterable[Path]] = None) -> List[str]:
    loaded: List[str] = []
    for directory in plugin_dirs(dirs):
        loaded.extend(load_plugin_dir(directory))
    return loaded


def bootstrap(verbose: bool = False) -> List[str]:
    """注册内置插件并扫描外部插件目录（幂等）。"""
    from . import builtins  # 延迟导入，避免循环依赖

    builtins.register_all()
    loaded = load_plugins()
    if verbose and loaded:
        print(f"[plugins] 已加载：{', '.join(loaded)}")
    return loaded

"""Visuals 公共合同：向其他插件暴露受控的自包含 HTML 渲染与预检能力，不泄露附件写入或浏览器实现。"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from agent.plugin_composition import ServiceKey


@dataclass(frozen=True, slots=True)
class VisualRenderResult:
    ok: bool
    title: str
    summary: str
    document: str = ""
    screenshot: bytes = b""
    error: str = ""
    draft: bool = False


class VisualRenderer(Protocol):
    def schema(self) -> dict[str, object]: ...

    def skill_dir(self) -> Path: ...

    async def render(
        self,
        *,
        title: str,
        summary: str,
        html: str,
        media: Mapping[str, str] | None = None,
        draft: bool = False,
        skip_preflight: bool = False,
    ) -> VisualRenderResult: ...


VISUAL_RENDERER = ServiceKey[VisualRenderer]("visuals.renderer.v1")

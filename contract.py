"""Design 公共合同：向其他插件暴露按会话隔离的设计画布工具、文档读写、实时通道与 HTML 快照发布能力。"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from agent.plugin_composition import ServiceKey


@dataclass(frozen=True, slots=True)
class DesignToolSpec:
    name: str
    description: str
    parameters: Mapping[str, object]


class DesignBridge(Protocol):
    def tool_specs(self) -> tuple[DesignToolSpec, ...]: ...

    async def call_tool(
        self,
        session: str,
        turn: str,
        name: str,
        arguments: Mapping[str, object],
    ) -> dict[str, object]: ...

    async def publish_html(
        self,
        session: str,
        turn: str,
        *,
        source: str,
        title: str,
        html: str,
        import_layers: bool = False,
    ) -> dict[str, object]: ...

    async def list_documents(self, session: str) -> list[dict[str, object]]: ...

    async def create_document(self, session: str, name: str) -> dict[str, object]: ...

    async def rename_document(self, session: str, document: str, name: str) -> dict[str, object]: ...

    async def read_document(self, session: str, document: str) -> tuple[int, bytes]: ...

    async def preview_document(self, session: str, document: str) -> str: ...

    async def write_document(self, session: str, document: str, data: bytes, *, base: int) -> dict[str, object]: ...

    async def fetch_font(self, url: str) -> tuple[int, str, bytes, str]: ...

    async def serve_live(self, socket: Any, session: str) -> None: ...


DESIGN_BRIDGE = ServiceKey[DesignBridge]("design.bridge.v1")

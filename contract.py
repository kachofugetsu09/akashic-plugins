"""内容注册、校验与一次解码视图的公共合同。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Protocol, TypedDict

from agent.plugin_composition import Context, Effect, ServiceKey
from plugins.ledger.contract import Bindings
from plugins.ledger.contract import ContentPart, ContentReferences, Message, Output, has_partial_text

ContentCheck = Callable[[ContentPart], ContentReferences]


class ContentView(Protocol):
    def check_metadata(self, metadata: Mapping[str, object]) -> None: ...
    @property
    def prompts(self) -> tuple[str, ...]: ...
    @property
    def checks(self) -> Mapping[str, ContentCheck]: ...
    async def decode(
        self, text: str, references: Sequence[Mapping[str, object]] = ()
    ) -> tuple[tuple[ContentPart, ...], Mapping[str, object]]: ...


class Content(Protocol):
    """注册普通结构声明；活视图只在 bind 的作用域内有效。"""

    def check_text(self, part: ContentPart) -> ContentReferences: ...
    def check_artifact(self, part: ContentPart) -> ContentReferences: ...
    def legacy_post_commit_effect(self, message: Message) -> str | None: ...
    async def register(
        self,
        ctx: Context,
        definition: Mapping[str, object],
        *,
        prepare: Callable[[], Mapping[str, object]] | None = None,
    ) -> Effect: ...
    def describe(self) -> Mapping[str, object]: ...
    def save_binding(self, bindings: Bindings) -> str: ...
    def bind(self) -> AbstractAsyncContextManager[ContentView]: ...


CONTENT = ServiceKey[Content]("content.v2")


# Fleet Citation/Meme 的文本协议使用这些值，Content 仍独占 wire 解码与引用校验。
@dataclass(frozen=True, slots=True)
class Reference:
    """调用方实际取得的引用证据；模型声明不能自己产生这些权限。"""

    ref: str
    resolved_ref: str | None = None
    retrieval_ref: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.ref, str) or not self.ref:
            raise ValueError("引用身份不能为空")
        if any(
            value is not None and (not isinstance(value, str) or not value)
            for value in (self.resolved_ref, self.retrieval_ref)
        ):
            raise ValueError("引用的解析目标与查询凭据必须是非空字符串或 None")


@dataclass(frozen=True, slots=True)
class TextSource:
    """原文与其字面区间，供协议同时判定显式声明和召回兜底。"""

    text: str
    literals: tuple[tuple[int, int], ...]

    def allows(self, start: int, end: int) -> bool:
        return not any(left < end and start < right for left, right in self.literals)

    def matches(self, pattern: re.Pattern[str]) -> Iterator[re.Match[str]]:
        return (
            match
            for match in pattern.finditer(self.text)
            if self.allows(match.start(), match.end())
        )


class SpanData(TypedDict):
    start: int
    end: int
    parts: tuple[ContentPart, ...]


DISPLAY_ARTIFACTS_KEY = "display_artifacts"
REPLY_PRESENTATION_KEY = "reply_presentation"


def display_artifact_entries(metadata: Mapping[str, object]) -> tuple[Mapping[str, object], ...]:
    """收集消息 metadata 中各内容协议声明的正文展示图片记录，保留顺序。"""
    entries: list[Mapping[str, object]] = []
    for value in metadata.values():
        if not isinstance(value, Mapping):
            continue
        raw = value.get(DISPLAY_ARTIFACTS_KEY)
        if not isinstance(raw, (list, tuple)):
            continue
        for item in raw:
            if isinstance(item, Mapping) and isinstance(item.get("artifact_id"), str) and item["artifact_id"]:
                entries.append(item)
    return tuple(entries)


def display_artifact_ids(metadata: Mapping[str, object]) -> frozenset[str]:
    """返回消息中标记为正文展示引用的 artifact_id 集合（下轮默认不重复喂像素）。"""
    return frozenset(
        str(item["artifact_id"]) for item in display_artifact_entries(metadata)
    )


def display_artifact_alts(metadata: Mapping[str, object]) -> dict[str, str]:
    """返回正文展示图片的 artifact_id -> 首条非空 alt 映射。"""
    alts: dict[str, str] = {}
    for item in display_artifact_entries(metadata):
        artifact_id = str(item["artifact_id"])
        alt = item.get("alt")
        if isinstance(alt, str) and alt.strip() and artifact_id not in alts:
            alts[artifact_id] = alt.strip()
    return alts


def is_partial_answer(message: Message) -> bool:
    """判断消息是否为已提交给用户、结束后保持展开的中间正文（partial_answer）。"""
    if not isinstance(message.body, Output) or message.body.finish != "continue" or has_partial_text(message.body):
        return False
    for value in message.metadata.values():
        if not isinstance(value, Mapping):
            continue
        pres = value.get(REPLY_PRESENTATION_KEY)
        if isinstance(pres, Mapping) and pres.get("phase") == "partial_answer":
            return True
    pres = message.metadata.get(REPLY_PRESENTATION_KEY)
    return isinstance(pres, Mapping) and pres.get("phase") == "partial_answer"


def is_published_output(message: Message) -> bool:
    """判断消息是否属于已发布给用户的正式正文（完整回复或 partial_answer）。"""
    if not isinstance(message.body, Output):
        return False
    return message.body.finish == "complete" or is_partial_answer(message)

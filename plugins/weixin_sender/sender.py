"""固定凭据的微信 iLink 独立出站发送器。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

import aiohttp

from plugins.channels.contract import AttachmentKind, AttachmentRef
from plugins.ledger.contract import ArtifactRead, ContentPart, Control, Message, MessageCatalog
from .client import (
    ILinkClient,
    ILinkConfig,
    ITEM_TYPE_FILE,
    ITEM_TYPE_IMAGE,
    ITEM_TYPE_VIDEO,
    UPLOAD_MEDIA_FILE,
    UPLOAD_MEDIA_IMAGE,
    UPLOAD_MEDIA_VIDEO,
)
from .context_cache import ContextTokenCache
from .markdown_filter import filter_markdown, split_text

Status = Literal["delivered", "rejected", "failed"]
_TEXT_CHUNK_LIMIT = 4000


@dataclass(frozen=True, slots=True)
class SendResult:
    """WeixinSender 的本地发送回执。"""

    status: Status
    provider_ids: tuple[str, ...] = ()
    error: str | None = None


class AttachmentReadError(ValueError):
    """本地附件不可读取。"""


@dataclass(frozen=True, slots=True)
class FilePart:
    ref: AttachmentRef
    data: bytes


async def read_content(
    message: Message,
    catalog: MessageCatalog,
    artifacts: ArtifactRead,
) -> tuple[str | FilePart, ...]:
    """先完整读取全部附件字节，再开始外发。"""
    if isinstance(message.body, Control):
        return ()
    refs = {
        ref.artifact_id: ref
        for ref in catalog.reader(message.session_id).attachments(message.message_id)
    }
    parts: list[str | FilePart] = []
    for part in message.body.parts:
        if not isinstance(part, ContentPart):
            continue
        if part.kind == "text":
            text = cast(str, part.value)
            if text.strip():
                parts.append(text)
        elif part.kind == "artifact_ref":
            ref = refs[cast(str, part.value)]
            try:
                lease = await artifacts.acquire(ref)
                try:
                    data = await lease.read_bytes(max_bytes=ref.size_bytes)
                finally:
                    await lease.aclose()
            except (ValueError, OSError) as error:
                raise AttachmentReadError(f"{type(error).__name__}: {error}") from error
            parts.append(FilePart(ref, data))
    return tuple(parts)


class WeixinSender:
    """实现 Delivery Sender 协议的微信个人号推送器。"""

    idempotent = False

    def __init__(
        self,
        client: aiohttp.ClientSession,
        ilink_cfg: ILinkConfig,
        catalog: MessageCatalog,
        artifacts: ArtifactRead,
        *,
        context_token_store: Path | None = None,
    ) -> None:
        self._ilink = ILinkClient(client)
        self._cfg = ilink_cfg
        self._catalog = catalog
        self._artifacts = artifacts
        self._cache = ContextTokenCache(store_path=context_token_store)

    async def query(self, key: str, address: str) -> SendResult | None:
        return None

    async def send(self, key: str, address: str, message: Message) -> SendResult:
        target = address.strip()
        if target.startswith("weixin:"):
            target = target[len("weixin:") :].strip()
        if not target:
            return SendResult(status="rejected", error="微信目标地址（user_id）不能为空")

        context_token = self._resolve_context_token(target, message)
        if not context_token:
            return SendResult(
                status="rejected",
                error="缺少微信 context_token，请先在微信给机器人发一条消息建立 24 小时内的回复上下文",
            )

        try:
            parts = await read_content(message, self._catalog, self._artifacts)
        except AttachmentReadError as error:
            return SendResult(status="rejected", error=f"微信本地附件读取失败：{error}")
        if not parts:
            return SendResult(status="rejected", error="消息没有可发送正文或附件")

        provider_ids: list[str] = []
        try:
            for part in parts:
                if isinstance(part, str):
                    for chunk in split_text(filter_markdown(part), _TEXT_CHUNK_LIMIT):
                        msg_id = await self._ilink.send_text(
                            self._cfg,
                            target=target,
                            context_token=context_token,
                            text=chunk,
                        )
                        if msg_id:
                            provider_ids.append(msg_id)
                else:
                    ref, data = part.ref, part.data
                    if ref.kind is AttachmentKind.IMAGE:
                        msg_id = await self._ilink.send_media_bytes(
                            self._cfg,
                            target=target,
                            context_token=context_token,
                            data=data,
                            upload_type=UPLOAD_MEDIA_IMAGE,
                            item_type=ITEM_TYPE_IMAGE,
                        )
                    elif (ref.media_type or "").lower().startswith("video/"):
                        msg_id = await self._ilink.send_media_bytes(
                            self._cfg,
                            target=target,
                            context_token=context_token,
                            data=data,
                            upload_type=UPLOAD_MEDIA_VIDEO,
                            item_type=ITEM_TYPE_VIDEO,
                        )
                    else:
                        msg_id = await self._ilink.send_media_bytes(
                            self._cfg,
                            target=target,
                            context_token=context_token,
                            data=data,
                            upload_type=UPLOAD_MEDIA_FILE,
                            item_type=ITEM_TYPE_FILE,
                            filename=ref.filename or ref.artifact_id,
                        )
                    if msg_id:
                        provider_ids.append(msg_id)
        except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError) as error:
            return SendResult(
                status="failed",
                provider_ids=tuple(provider_ids),
                error=f"微信推送失败：{error}",
            )

        return SendResult(status="delivered", provider_ids=tuple(provider_ids))

    def _resolve_context_token(self, target: str, message: Message) -> str:
        # 1. 优先从会话最近的入站消息 metadata 中查找 context_token
        reader = self._catalog.reader(message.session_id)
        try:
            page = reader.page(limit=30)
            for item in reversed(page.messages):
                body = item.body
                if isinstance(body, Control):
                    continue
                for p in body.parts:
                    if isinstance(p, ContentPart) and p.kind == "channel.origin" and isinstance(p.value, dict):
                        tok = p.value.get("context_token")
                        if isinstance(tok, str) and tok.strip():
                            return tok.strip()
        except Exception:
            pass
        # 2. 回退到持久化的 context_token 缓存
        return self._cache.get(target) or ""

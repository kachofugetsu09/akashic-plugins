"""固定凭据的 QQ 官方机器人独立出站发送器。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, cast

import aiohttp

from plugins.channels.contract import AttachmentKind, AttachmentRef
from plugins.ledger.contract import ArtifactRead, ContentPart, Control, Message, MessageCatalog
from .client import (
    QQ_MEDIA_FILE,
    QQ_MEDIA_IMAGE,
    QQ_MEDIA_VIDEO,
    QQ_MEDIA_VOICE,
    QQAPIStatusError,
    QQBotClient,
    QQTarget,
    parse_target,
    supports_qq_voice_upload,
)
from .face_tags import split_text, strip_inline_markup

Status = Literal["delivered", "rejected", "failed"]
_TEXT_CHUNK_LIMIT = 2000


@dataclass(frozen=True, slots=True)
class SendResult:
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


class QQSender:
    """实现 Delivery Sender 协议的 QQ 官方机器人推送器。"""

    idempotent = False

    def __init__(
        self,
        client: QQBotClient,
        *,
        markdown_support: bool,
        catalog: MessageCatalog,
        artifacts: ArtifactRead,
    ) -> None:
        self._client = client
        self._markdown_support = markdown_support
        self._catalog = catalog
        self._artifacts = artifacts

    async def query(self, key: str, address: str) -> SendResult | None:
        return None

    async def send(self, key: str, address: str, message: Message) -> SendResult:
        try:
            target = parse_target(address)
        except ValueError as error:
            return SendResult(status="rejected", error=str(error))

        try:
            parts = await read_content(message, self._catalog, self._artifacts)
        except AttachmentReadError as error:
            return SendResult(status="rejected", error=f"QQ 本地附件读取失败：{error}")
        if not parts:
            return SendResult(status="rejected", error="消息没有可发送正文或附件")

        provider_ids: list[str] = []
        try:
            for part in parts:
                if isinstance(part, str):
                    use_md = self._markdown_support and target.kind != "channel"
                    rendered = part if use_md else strip_inline_markup(part)
                    for chunk in split_text(rendered, _TEXT_CHUNK_LIMIT):
                        msg_id = await self._client.send_text(target, chunk, markdown=use_md)
                        if msg_id:
                            provider_ids.append(msg_id)
                else:
                    msg_id = await self._send_file(target, part.ref, part.data)
                    if msg_id:
                        provider_ids.append(msg_id)
        except (QQAPIStatusError, aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError) as error:
            return SendResult(
                status="failed",
                provider_ids=tuple(provider_ids),
                error=f"QQ 推送失败：{error}",
            )

        return SendResult(status="delivered", provider_ids=tuple(provider_ids))

    async def _send_file(self, target: QQTarget, ref: AttachmentRef, data: bytes) -> str:
        if target.kind == "channel":
            raise ValueError("QQ 频道目标不支持发送附件")
        media_type = (ref.media_type or "").lower()
        filename = ref.filename or ref.artifact_id
        if ref.kind is AttachmentKind.IMAGE:
            file_type = QQ_MEDIA_IMAGE
        elif media_type.startswith("video/"):
            file_type = QQ_MEDIA_VIDEO
        elif media_type.startswith("audio/"):
            if not supports_qq_voice_upload(filename, media_type):
                raise ValueError("QQ 语音附件仅支持 SILK/AMR/WAV/MP3 格式")
            file_type = QQ_MEDIA_VOICE
        else:
            file_type = QQ_MEDIA_FILE
        file_info = await self._client.upload_media(
            target,
            file_type=file_type,
            data=data,
            filename=filename if file_type == QQ_MEDIA_FILE else "",
        )
        return await self._client.send_media(target, file_info=file_info)

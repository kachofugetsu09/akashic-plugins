"""仅重试明确未发送的 Telegram 请求；不确定效果交还 Delivery。支持跨调用限流协同、话题路由与群聊引用回复。"""

from __future__ import annotations

import asyncio
from typing import Any
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
from typing import Literal, Mapping, cast
import weakref

import aiohttp
from telegramify_markdown.converter import convert_with_segments
from telegramify_markdown.entity import MessageEntity, split_entities

from plugins.channels.contract import (
    DURABLE_PROVIDER_MESSAGE_ID,
    AttachmentKind,
    AttachmentRef,
)
from plugins.ledger.contract import (
    ArtifactRead,
    ContentPart,
    Control,
    Output,
    has_partial_text,
    Input,
    Message,
    MessageCatalog,
)

Status = Literal["delivered", "rejected", "failed"]


@dataclass(frozen=True, slots=True)
class SendResult:
    """Telegram provider 的本地结果；Delivery 在注册边界重新校验它。"""

    status: Status
    provider_ids: tuple[str, ...] = ()
    error: str | None = None


class AttachmentReadError(ValueError):
    """已验证引用的字节当前不可读取；修复后可重新准备发送。"""


@dataclass(frozen=True, slots=True)
class File:
    ref: AttachmentRef
    data: bytes


def _parse_address(address: str) -> tuple[int, int | None]:
    raw = address.strip()
    thread_id: int | None = None
    if "/" in raw:
        chat_part, topic_part = raw.split("/", 1)
        chat_part = chat_part.strip()
        topic_part = topic_part.strip()
        if topic_part:
            parsed_topic = int(topic_part)
            if parsed_topic <= 0:
                raise ValueError("Telegram message_thread_id 必须为正整数")
            thread_id = parsed_topic
    else:
        chat_part = raw
    chat_id = int(chat_part)
    if chat_id == 0:
        raise ValueError("Telegram chat_id 不能为 0")
    return chat_id, thread_id


def _resolve_group_reply_message_id(
    message: Message,
    catalog: MessageCatalog,
    chat_id: int,
) -> int | None:
    """在群聊/超级群中为首条分片提取触发本轮的原消息 ID 以挂载 reply_parameters。"""
    if chat_id > 0:
        return None
    reader = catalog.reader(message.session_id)
    latest_in = reader.latest_input(message.source, through_seq=message.seq)
    if latest_in is None or not isinstance(latest_in.body, Input):
        return None
    for part in latest_in.body.parts:
        if part.kind == "channel.origin" and isinstance(part.value, Mapping):
            raw_pid = part.value.get(DURABLE_PROVIDER_MESSAGE_ID) or part.value.get("message_id")
            if isinstance(raw_pid, str) and raw_pid.isdigit():
                val = int(raw_pid)
                if val > 0:
                    return val
            elif isinstance(raw_pid, int) and raw_pid > 0:
                return raw_pid
    return None


class _BotSendGate:
    """跨短命 TelegramSender 实例共享同一 Bot Token 的每会话节流与 429 冷却期。"""

    def __init__(
        self,
        *,
        chat_interval_s: float = 1.05,
        global_interval_s: float = 0.05,
    ) -> None:
        self._chat_interval_s = chat_interval_s
        self._global_interval_s = global_interval_s
        self._chat_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._global_lock = asyncio.Lock()
        self._next_chat_at: dict[int, float] = {}
        self._next_global_at: float = 0.0

    def chat_lock(self, chat_id: int) -> asyncio.Lock:
        lock = self._chat_locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[chat_id] = lock
        return lock

    async def wait_turn(self, chat_id: int) -> None:
        now = asyncio.get_running_loop().time()
        wait_chat = self._next_chat_at.get(chat_id, 0.0) - now
        if wait_chat > 0:
            await asyncio.sleep(wait_chat)
        async with self._global_lock:
            now2 = asyncio.get_running_loop().time()
            wait_global = self._next_global_at - now2
            if wait_global > 0:
                await asyncio.sleep(wait_global)
            self._next_global_at = (
                asyncio.get_running_loop().time() + self._global_interval_s
            )

    def mark_sent(self, chat_id: int) -> None:
        now = asyncio.get_running_loop().time()
        self._next_chat_at[chat_id] = max(
            self._next_chat_at.get(chat_id, 0.0),
            now + self._chat_interval_s,
        )
        if len(self._next_chat_at) > 256:
            for cid, ts in list(self._next_chat_at.items()):
                if ts <= now:
                    self._next_chat_at.pop(cid, None)

    def mark_rate_limit(self, chat_id: int, delay_s: float) -> None:
        now = asyncio.get_running_loop().time()
        until = now + max(delay_s, self._chat_interval_s)
        self._next_chat_at[chat_id] = max(self._next_chat_at.get(chat_id, 0.0), until)
        self._next_global_at = max(self._next_global_at, now + self._global_interval_s)


_SHARED_CHAT_GATES_ATTR = "_akashic_telegram_chat_gates_v1"
_MAX_SHARED_CHAT_GATES = 512


def get_shared_chat_gate(chat_id: int) -> dict[str, Any]:
    """获取同进程跨 Telegram 插件共享的轻量 per-chat 发送锁与终态计数器（无跨插件导入耦合）。"""
    import sys

    table = getattr(sys, _SHARED_CHAT_GATES_ATTR, None)
    if not isinstance(table, OrderedDict):
        table = OrderedDict()
        setattr(sys, _SHARED_CHAT_GATES_ATTR, table)
    entry = table.get(chat_id)
    if isinstance(entry, dict) and isinstance(entry.get("lock"), asyncio.Lock):
        table.move_to_end(chat_id)
        return entry
    entry = {
        "lock": asyncio.Lock(),
        "sending_final": 0,
        "cooldown_until": 0.0,
    }
    table[chat_id] = entry
    while len(table) > _MAX_SHARED_CHAT_GATES:
        oldest_cid, oldest_entry = next(iter(table.items()))
        oldest_lock = oldest_entry.get("lock")
        if (
            isinstance(oldest_lock, asyncio.Lock) and oldest_lock.locked()
        ) or int(oldest_entry.get("sending_final", 0)) > 0:
            break
        table.pop(oldest_cid, None)
    return entry


_BOT_GATES: OrderedDict[str, _BotSendGate] = OrderedDict()
_MAX_BOT_GATES = 64


def _gate_for(api_base: str, token: str) -> _BotSendGate:
    digest = hashlib.sha256(f"{api_base.rstrip('/')}|{token}".encode("utf-8")).hexdigest()[:24]
    gate = _BOT_GATES.get(digest)
    if gate is not None:
        _BOT_GATES.move_to_end(digest)
        return gate
    gate = _BotSendGate()
    _BOT_GATES[digest] = gate
    while len(_BOT_GATES) > _MAX_BOT_GATES:
        _BOT_GATES.popitem(last=False)
    return gate


def _split_utf16_plain(text: str, max_units: int = 4090) -> list[str]:
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned.encode("utf-16-le")) // 2 <= max_units:
        return [cleaned]
    chunks: list[str] = []
    rest = cleaned
    while rest:
        if len(rest.encode("utf-16-le")) // 2 <= max_units:
            piece = rest.strip()
            if piece:
                chunks.append(piece)
            break
        used = 0
        buf: list[str] = []
        for ch in rest:
            u = 2 if ord(ch) > 0xFFFF else 1
            if used + u > max_units:
                break
            buf.append(ch)
            used += u
        prefix = "".join(buf)
        cut = len(prefix)
        nl = prefix.rfind("\n", max(1, cut // 2), cut)
        if nl > 0:
            cut = nl + 1
        piece = rest[:cut].strip()
        if piece:
            chunks.append(piece)
        rest = rest[cut:].lstrip()
    return chunks


def _strip_chunk(
    text: str,
    entities: list[MessageEntity],
) -> tuple[str, list[MessageEntity]]:
    """Trim chunk newlines while keeping Telegram UTF-16 entity offsets valid."""

    leading = len(text) - len(text.lstrip("\n"))
    trailing = len(text) - len(text.rstrip("\n"))
    if leading == 0 and trailing == 0:
        return text, entities
    end = len(text) - trailing if trailing else len(text)
    stripped = text[leading:end]
    if not stripped:
        return "", []
    limit = len(stripped.encode("utf-16-le")) // 2
    adjusted: list[MessageEntity] = []
    for entity in entities:
        offset = entity.offset - leading
        end_offset = offset + entity.length
        if end_offset <= 0 or offset >= limit:
            continue
        offset = max(0, offset)
        end_offset = min(limit, end_offset)
        if end_offset > offset:
            adjusted.append(
                MessageEntity(
                    type=entity.type,
                    offset=offset,
                    length=end_offset - offset,
                    url=entity.url,
                    language=entity.language,
                    custom_emoji_id=entity.custom_emoji_id,
                )
            )
    return stripped, adjusted


async def read_content(
    message: Message, catalog: MessageCatalog, artifacts: ArtifactRead
) -> tuple[str | File, ...]:
    """先读完全部附件，避免发送正文后才发现文件损坏。"""
    if isinstance(message.body, Control):
        return ()
    reader = catalog.reader(message.session_id)
    refs = {
        ref.artifact_id: ref
        for ref in reader.attachments(message.message_id)
    }
    needed_ids = {
        cast(str, part.value)
        for part in message.body.parts
        if isinstance(part, ContentPart) and part.kind == "artifact_ref"
    }
    if (
        isinstance(message.body, Output) and message.body.finish == "complete"
        and needed_ids - refs.keys()
        and hasattr(reader, "latest_input_seq")
        and hasattr(reader, "scan")
        and hasattr(reader, "attachments_for")
    ):
        latest_input = reader.latest_input_seq(message.source, through_seq=message.seq)
        prior_ids = reader.scan(
            lambda rows: tuple(row.message_id for row in rows if has_partial_text(row.body)),
            source=message.source,
            after_seq=-1 if latest_input is None else latest_input,
            through_seq=message.seq - 1,
        )
        if prior_ids:
            for ref in reader.attachments_for(prior_ids):
                refs.setdefault(ref.artifact_id, ref)
    parts: list[str | File] = []
    for part in message.body.parts:
        if not isinstance(part, ContentPart):
            continue
        if part.kind == "text":
            text = cast(str, part.value)
            if text.strip():
                parts.append(text)
        elif part.kind == "artifact_ref":
            art_id = cast(str, part.value)
            ref = refs.get(art_id)
            if ref is None:
                raise AttachmentReadError(f"消息缺少已登记附件元数据: {art_id}")
            try:
                lease = await artifacts.acquire(ref)
                try:
                    if lease.ref != ref:
                        raise ValueError("附件租约身份不匹配")
                    data = await lease.read_bytes(max_bytes=max(ref.size_bytes, 1))
                    if len(data) != ref.size_bytes:
                        raise ValueError("附件字节长度与登记不一致")
                    if hashlib.sha256(data).hexdigest() != ref.sha256:
                        raise ValueError("附件 SHA-256 校验不一致")
                finally:
                    await lease.aclose()
            except (ValueError, OSError, RuntimeError) as error:
                raise AttachmentReadError(f"{type(error).__name__}: {error}") from error
            parts.append(File(ref, data))
    return tuple(parts)


@dataclass(frozen=True, slots=True)
class Request:
    method: str
    fields: dict[str, object]
    file: File | None = None


class TelegramSender:
    idempotent = False

    def __init__(
        self,
        client: aiohttp.ClientSession,
        api_base: str,
        token: str,
        catalog: MessageCatalog,
        artifacts: ArtifactRead,
    ):
        self._client = client
        self._url = api_base.rstrip("/") + "/bot" + token
        self._gate = _gate_for(api_base, token)
        self._catalog = catalog
        self._artifacts = artifacts

    async def query(self, key: str, address: str) -> SendResult | None:
        del key, address
        return None

    async def send(self, key: str, address: str, message: Message) -> SendResult:
        """先准备所有正文与附件，再逐项记录明确的 provider 回执。"""
        del key
        try:
            chat_id, thread_id = _parse_address(address)
        except ValueError:
            return SendResult(
                status="rejected",
                error="Telegram 地址必须是整数 chat_id 或 chat_id/thread_id",
            )
        try:
            parts = await read_content(message, self._catalog, self._artifacts)
        except AttachmentReadError as error:
            return SendResult(
                status="rejected", error=f"Telegram 本地材料读取失败：{error}"
            )

        reply_to_id = _resolve_group_reply_message_id(message, self._catalog, chat_id)
        requests: list[Request] = []
        for part in parts:
            if isinstance(part, str):
                try:
                    text, entities, _ = convert_with_segments(part)
                    chunks = split_entities(text, entities, 4090)
                except Exception:
                    chunks = [(piece, []) for piece in _split_utf16_plain(part, 4090)]
                for chunk_text, chunk_entities in chunks:
                    chunk_text, chunk_entities = _strip_chunk(chunk_text, chunk_entities)
                    if chunk_text:
                        fields: dict[str, object] = {
                            "chat_id": chat_id,
                            "text": chunk_text,
                            "entities": [item.to_dict() for item in chunk_entities],
                        }
                        if thread_id is not None:
                            fields["message_thread_id"] = thread_id
                        if reply_to_id is not None and not requests:
                            fields["reply_parameters"] = {
                                "message_id": reply_to_id,
                                "allow_sending_without_reply": True,
                            }
                        requests.append(Request("sendMessage", fields))
            else:
                method = (
                    "sendPhoto"
                    if part.ref.kind == AttachmentKind.IMAGE
                    else "sendDocument"
                )
                media_fields: dict[str, object] = {"chat_id": chat_id}
                if thread_id is not None:
                    media_fields["message_thread_id"] = thread_id
                if reply_to_id is not None and not requests:
                    media_fields["reply_parameters"] = {
                        "message_id": reply_to_id,
                        "allow_sending_without_reply": True,
                    }
                requests.append(Request(method, media_fields, part))
        if not requests:
            return SendResult(status="rejected", error="消息没有可发送正文或附件")

        shared_gate = get_shared_chat_gate(chat_id)
        shared_gate["sending_final"] = int(shared_gate.get("sending_final", 0)) + 1
        try:
            async with cast(asyncio.Lock, shared_gate["lock"]):
                async with self._gate.chat_lock(chat_id):
                    return await self._send_requests_locked(chat_id, requests)
        finally:
            shared_gate["sending_final"] = max(0, int(shared_gate.get("sending_final", 1)) - 1)

    async def _send_requests_locked(
        self, chat_id: int, requests: list[Request]
    ) -> SendResult:
        provider_ids: list[str] = []
        if True:
            for request in requests:
                try:
                    status, body = await self._post_with_retry(chat_id, request)
                except aiohttp.ClientConnectorError:
                    return SendResult(
                        status="failed" if provider_ids else "rejected",
                        provider_ids=tuple(provider_ids),
                        error="Telegram 连接建立失败，已用尽重试；当前分片未发送",
                    )
                except (aiohttp.ClientError, TimeoutError):
                    return SendResult(
                        status="failed",
                        provider_ids=tuple(provider_ids),
                        error="Telegram 连接或回执未确认",
                    )
                try:
                    result = json.loads(body)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    return SendResult(
                        status="failed",
                        provider_ids=tuple(provider_ids),
                        error="Telegram 回执不是 JSON",
                    )
                if not isinstance(result, dict):
                    return SendResult(
                        status="failed",
                        provider_ids=tuple(provider_ids),
                        error="Telegram 回执结构无效",
                    )
                result = cast(dict[str, object], result)
                if (
                    result.get("ok") is False
                    and status == 400
                    and request.method == "sendMessage"
                    and "entities" in request.fields
                    and "entities" in str(result.get("description", "")).lower()
                ):
                    plain_req = Request(
                        "sendMessage",
                        {k: v for k, v in request.fields.items() if k != "entities"},
                    )
                    status, body = await self._post_with_retry(chat_id, plain_req)
                    try:
                        parsed_retry = json.loads(body)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        return SendResult(
                            status="failed",
                            provider_ids=tuple(provider_ids),
                            error="Telegram 纯文本降级回执不是 JSON",
                        )
                    if not isinstance(parsed_retry, dict):
                        return SendResult(
                            status="failed",
                            provider_ids=tuple(provider_ids),
                            error="Telegram 纯文本降级回执结构无效",
                        )
                    result = cast(dict[str, object], parsed_retry)
                if result.get("ok") is False and 400 <= status < 500:
                    return SendResult(
                        status="failed" if provider_ids else "rejected",
                        provider_ids=tuple(provider_ids),
                        error=f"Telegram 拒绝请求（HTTP {status}）",
                    )
                raw_data = result.get("result")
                data = cast(dict[str, object], raw_data) if isinstance(raw_data, dict) else None
                if (
                    status != 200
                    or result.get("ok") is not True
                    or not isinstance(data, dict)
                    or type(data.get("message_id")) is not int
                ):
                    return SendResult(
                        status="failed",
                        provider_ids=tuple(provider_ids),
                        error="Telegram 回执缺少已确认消息",
                    )
                self._gate.mark_sent(chat_id)
                provider_ids.append(str(data["message_id"]))
        return SendResult(status="delivered", provider_ids=tuple(provider_ids))

    async def _post_with_retry(
        self, chat_id: int, request: Request
    ) -> tuple[int, bytes]:
        waited = 0.0
        for attempt in range(5):
            await self._gate.wait_turn(chat_id)
            try:
                status, body = await self._post(request)
            except aiohttp.ClientConnectorError:
                if attempt == 4:
                    raise
                delay = float(2**attempt)
            else:
                if status != 429 or attempt == 4:
                    return status, body
                try:
                    parsed: object = json.loads(body)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    return status, body
                if not isinstance(parsed, dict):
                    return status, body
                result = cast(dict[str, object], parsed)
                if result.get("ok") is not False:
                    return status, body
                parameters = result.get("parameters")
                retry_after = (
                    cast(dict[str, object], parameters).get("retry_after")
                    if isinstance(parameters, dict)
                    else None
                )
                if (
                    not isinstance(retry_after, (int, float))
                    or isinstance(retry_after, bool)
                    or retry_after < 0
                    or waited + float(retry_after) > 60.0
                ):
                    return status, body
                delay = float(retry_after) + 0.5
                self._gate.mark_rate_limit(chat_id, delay)
                sg = get_shared_chat_gate(chat_id)
                sg["cooldown_until"] = max(float(sg.get("cooldown_until", 0.0)), asyncio.get_running_loop().time() + delay)
            waited += delay
            await asyncio.sleep(delay)
        raise AssertionError("retry loop must return or raise")

    async def _post(self, request: Request) -> tuple[int, bytes]:
        """只提交一次 HTTP 请求；不把含 token 的 URL 写入日志或错误回执。"""
        url = self._url + "/" + request.method
        if request.file is None:
            async with self._client.post(
                url, json=request.fields, allow_redirects=False
            ) as response:
                return response.status, await response.read()
        file = request.file
        field = "photo" if request.method == "sendPhoto" else "document"
        form = aiohttp.FormData()
        for name, value in request.fields.items():
            if isinstance(value, (dict, list)):
                form.add_field(name, json.dumps(value, ensure_ascii=False))
            else:
                form.add_field(name, str(value))
        form.add_field(
            field,
            file.data,
            filename=file.ref.filename or "attachment",
            content_type=file.ref.media_type or "application/octet-stream",
        )
        async with self._client.post(
            url, data=form, allow_redirects=False
        ) as response:
            return response.status, await response.read()

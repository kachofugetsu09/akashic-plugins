from __future__ import annotations

import asyncio
import codecs
import hashlib
import json
import posixpath
from collections import Counter, OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, cast

from plugins.models.contract import (
    MAX_AUDIO_DATA_URI_TOTAL_BYTES,
    MAX_AUDIO_FILE_BYTES,
    MAX_AUDIO_TOTAL_BYTES,
    MAX_IMAGE_DATA_URI_TOTAL_BYTES,
    MAX_IMAGE_FILE_BYTES,
    MAX_IMAGE_TOTAL_BYTES,
    SUPPORTED_AUDIO_MIME_TYPES,
    encode_audio_bytes,
    encode_image_bytes,
    rejected_segments,
)
from plugins.channels.contract import (
    AttachmentKind,
    AttachmentRef,
)
from plugins.content.contract import display_artifact_ids
from plugins.ledger.contract import (
    ContentPart,
    Control,
    Message,
    Output,
    ToolCall,
    ToolResult,
    json_value,
)
from core.common.frozen_json import freeze_json, frozen_memo
from plugins.ledger.contract import ArtifactRead
from plugins.models.contract import MODEL_CONTENT as MODEL_CONTENT


# 文本类附件直接把内容交给模型：模型没有按 artifact 读文件的工具，只给元数据等于没传。
# 历史里的附件每轮都会重新投影，预算按 token 成本保守取（48KB 约 1.2 万 token）。
MAX_TEXT_FILE_BYTES = 48 * 1024
MAX_TEXT_TOTAL_BYTES = 160 * 1024
# 存储层异常可能带绝对路径，模型和用户只看这句固定说明；真实原因留在异常链和日志里。
_ARTIFACT_UNAVAILABLE = "附件文件已丢失或校验失败，请重新上传"
_TEXT_MEDIA_TYPES = frozenset({
    "application/json", "application/ld+json", "application/xml", "application/yaml", "application/x-yaml",
    "application/toml", "application/javascript", "application/x-javascript", "application/typescript",
    "application/x-sh", "application/x-python", "application/sql", "application/x-ndjson",
})
# mimetypes 猜不出或猜错（.ts 会被当成 video/mp2t）的常见源码与配置扩展名。
_TEXT_EXTENSIONS = frozenset({
    ".txt", ".md", ".markdown", ".rst", ".log", ".csv", ".tsv", ".json", ".jsonl", ".ndjson", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".conf", ".env", ".xml", ".html", ".css", ".scss", ".py", ".pyi", ".js", ".mjs",
    ".cjs", ".jsx", ".ts", ".tsx", ".mts", ".vue", ".svelte", ".go", ".rs", ".java", ".kt", ".swift", ".c",
    ".h", ".cc", ".cpp", ".hpp", ".cs", ".rb", ".php", ".lua", ".sh", ".bash", ".zsh", ".fish", ".sql",
    ".graphql", ".proto", ".diff", ".patch", ".gitignore", ".dockerfile", ".tex", ".r", ".dart", ".zig",
})


def _audio_like(ref: AttachmentRef) -> bool:
    media = (ref.media_type or "").split(";", 1)[0].strip().lower()
    return media in SUPPORTED_AUDIO_MIME_TYPES


def _text_like(ref: AttachmentRef) -> bool:
    media = (ref.media_type or "").split(";", 1)[0].strip().lower()
    if media.startswith("text/") or media in _TEXT_MEDIA_TYPES or media.endswith(("+json", "+xml")):
        return True
    name = (ref.filename or "").lower()
    extension = posixpath.splitext(name)[1] or (name if name.startswith(".") else "")
    return extension in _TEXT_EXTENSIONS or name in {"dockerfile", "makefile", "readme", "license"}


# 读前缀并按 UTF-8 解码；带 NUL 或含非法字节的视为二进制，不交给模型。
# 截断处可能落在合法多字节字符中间：增量解码器只把这种未写完的尾部留在缓冲里丢掉，非法字节照常报错。
def _decode_text(raw: bytes, *, truncated: bool) -> str | None:
    if b"\x00" in raw:
        return None
    try:
        return codecs.getincrementaldecoder("utf-8")().decode(raw, final=not truncated)
    except UnicodeDecodeError:
        return None


# 有预算时读入文本附件内容，写回附件标签里的状态说明；返回实际计入预算的字节数与内容块。
# 同一附件在历史里出现几次，正文就投影几次：单份额度按出现次数分摊，返回的成本已乘上次数。
async def _text_view(reader: ArtifactRead, ref: AttachmentRef, label: dict[str, object], *,
                     remaining: int, occurrences: int, current: bool) -> tuple[int, Mapping[str, Any] | None]:
    # 1. 预算用完时只说明未提供，原附件不变
    if remaining // occurrences <= 0:
        label["text_status"] = "本次未提供文本内容；文本附件预算已用完"
        return 0, None
    if ref.size_bytes == 0:
        label["text_status"] = "空文件"
        return 0, None
    limit = min(MAX_TEXT_FILE_BYTES, remaining // occurrences)
    truncated = ref.size_bytes > limit
    # 2. 只读前缀：超长文件给开头部分并写明；文件读不到时当前输入明确失败，历史附件只说明未提供
    try:
        lease = await reader.acquire(ref)
        try:
            raw = await lease.read_chunk(offset=0, max_bytes=min(limit, ref.size_bytes))
        finally:
            await lease.aclose()
    except (OSError, ValueError) as error:
        if current:
            raise ValueError(_ARTIFACT_UNAVAILABLE) from error
        label["text_status"] = f"本次未提供文本内容：{_ARTIFACT_UNAVAILABLE}"
        return 0, None
    text = _decode_text(raw, truncated=truncated)
    if text is None:
        label["text_status"] = "不是 UTF-8 文本；未提供内容"
        return 0, None
    if truncated:
        label["text_status"] = f"内容过长，只提供前 {len(raw) // 1024}KB（共 {ref.size_bytes // 1024}KB）"
    # 3. 内容放在独立文本块里，与附件标签分开，避免 JSON 转义把代码弄得难读
    return len(raw) * occurrences, {"type": "text", "text": f"<attachment_text artifact_id=\"{ref.artifact_id}\">\n{text}\n</attachment_text>"}


@dataclass
class _MediaBudget:
    max_file_bytes: int
    max_total_bytes: int
    max_uri_total_bytes: int
    status_key: str
    unsupported_status: str
    error_prefix: str
    current_overflow_error: str
    exhausted_status: str
    raw_bytes: int = 0
    encoded_bytes: int = 0
    exhausted: bool = False


async def _load_media_block(
    reader: ArtifactRead,
    ref: AttachmentRef,
    label: dict[str, object],
    *,
    accepts: bool,
    current: bool,
    occurrences: int,
    budget: _MediaBudget,
    cache_key: str,
    encoder: Callable[[bytes], str],
    make_block: Callable[[str], Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    if not accepts:
        label[budget.status_key] = budget.unsupported_status
        return None
    raw_cost = ref.size_bytes * occurrences
    fits = (
        not budget.exhausted
        and ref.size_bytes <= budget.max_file_bytes
        and budget.raw_bytes + raw_cost <= budget.max_total_bytes
    )
    if fits:
        try:
            candidate = await _encoded_media(
                reader,
                ref,
                max_bytes=budget.max_file_bytes,
                cache_key=cache_key,
                encoder=encoder,
            )
        except ValueError as error:
            if current:
                raise
            label[budget.status_key] = f"{budget.error_prefix}{error}"
            return None
        encoded_cost = len(candidate) * occurrences
        fits = budget.encoded_bytes + encoded_cost <= budget.max_uri_total_bytes
        if fits:
            budget.raw_bytes += raw_cost
            budget.encoded_bytes += encoded_cost
            return make_block(candidate)
        del candidate
    if current:
        raise ValueError(budget.current_overflow_error)
    budget.exhausted = True
    label[budget.status_key] = budget.exhausted_status
    return None


def filter_replay_attachments(
    messages: Sequence[Message],
    refs: Sequence[AttachmentRef],
) -> tuple[AttachmentRef, ...]:
    """在图片预算计算前排除 Output 中仅用于正文展示的 artifact_ref，避免重复占用预算。"""
    if not refs or not messages:
        return tuple(refs)
    by_id: dict[str, AttachmentRef] = {}
    for ref in refs:
        by_id.setdefault(ref.artifact_id, ref)
    rejected = rejected_segments(messages)
    kept: list[AttachmentRef] = []
    for message in messages:
        body = message.body
        if isinstance(body, Control) or message.message_id in rejected:
            continue
        if isinstance(body, ToolResult) and body.call_ref.message_id in rejected:
            continue
        skip = display_artifact_ids(message.metadata) if isinstance(body, Output) else frozenset()
        for part in body.parts:
            if isinstance(part, ContentPart) and part.kind == "artifact_ref":
                art_id = str(part.value)
                if art_id in skip:
                    continue
                ref = by_id.get(art_id)
                if ref is not None:
                    kept.append(ref)
    return tuple(kept)


async def load_artifacts(
    reader: ArtifactRead,
    refs: Sequence[AttachmentRef],
    *,
    accepts_images: bool,
    current_artifact_ids: frozenset[str],
    accepts_audio: bool = False,
) -> Mapping[str, tuple[Mapping[str, Any], ...]]:
    """有界构造本次图片、音频与文本附件视图；当前 Input 优先，其余按最近引用优先。"""
    # 1. 一个 artifact 的所有出现共用投影，资源预算按实际出现次数计费。
    counts = Counter(ref.artifact_id for ref in refs)
    recent = {ref.artifact_id: ref for ref in reversed(refs)}
    ordered = sorted(recent.values(), key=lambda ref: ref.artifact_id not in current_artifact_ids)
    content: dict[str, tuple[Mapping[str, Any], ...]] = {}
    text_bytes = 0
    image_budget = _MediaBudget(
        max_file_bytes=MAX_IMAGE_FILE_BYTES,
        max_total_bytes=MAX_IMAGE_TOTAL_BYTES,
        max_uri_total_bytes=MAX_IMAGE_DATA_URI_TOTAL_BYTES,
        status_key="image_status",
        unsupported_status="当前模型不接收图片；未提供图片内容",
        error_prefix="本次未提供图片内容：",
        current_overflow_error="当前输入图片超过临时图片视图资源预算，请减少或压缩图片",
        exhausted_status="本次未提供图片内容；临时图片视图资源预算已用完",
    )
    audio_budget = _MediaBudget(
        max_file_bytes=MAX_AUDIO_FILE_BYTES,
        max_total_bytes=MAX_AUDIO_TOTAL_BYTES,
        max_uri_total_bytes=MAX_AUDIO_DATA_URI_TOTAL_BYTES,
        status_key="audio_status",
        unsupported_status="当前模型不支持音频输入；未提供音频内容",
        error_prefix="本次未提供音频内容：",
        current_overflow_error="当前输入音频超过临时音频视图资源预算，请减少或压缩音频",
        exhausted_status="本次未提供音频内容；临时音频视图资源预算已用完",
    )
    for ref in ordered:
        label: dict[str, object] = {"artifact": asdict(ref)}
        media_block: Mapping[str, Any] | None = None
        text_block: Mapping[str, Any] | None = None
        current = ref.artifact_id in current_artifact_ids
        occurrences = counts[ref.artifact_id]
        if ref.kind is AttachmentKind.FILE and _audio_like(ref):
            media_block = await _load_media_block(
                reader,
                ref,
                label,
                accepts=accepts_audio,
                current=current,
                occurrences=occurrences,
                budget=audio_budget,
                cache_key=f"audio:{ref.media_type or ''}:{ref.sha256}",
                encoder=lambda raw, filename=ref.filename, media_type=ref.media_type: encode_audio_bytes(
                    raw, filename=filename, media_type=media_type
                )[1],
                make_block=lambda uri: {"type": "input_audio", "audio_url": uri},
            )
        elif ref.kind is AttachmentKind.FILE and _text_like(ref):
            cost, text_block = await _text_view(
                reader,
                ref,
                label,
                remaining=MAX_TEXT_TOTAL_BYTES - text_bytes,
                occurrences=occurrences,
                current=current,
            )
            text_bytes += cost
        elif ref.kind is AttachmentKind.IMAGE:
            media_block = await _load_media_block(
                reader,
                ref,
                label,
                accepts=accepts_images,
                current=current,
                occurrences=occurrences,
                budget=image_budget,
                cache_key=ref.sha256,
                encoder=encode_image_bytes,
                make_block=lambda uri: {"type": "image_url", "image_url": {"url": uri}},
            )
        blocks: list[Mapping[str, Any]] = [
            {"type": "text", "text": json.dumps(label, ensure_ascii=False)},
        ]
        if media_block is not None:
            blocks.append(media_block)
        if text_block is not None:
            blocks.append(text_block)
        content[ref.artifact_id] = tuple(blocks)
    return cast(Mapping[str, tuple[Mapping[str, Any], ...]], freeze_json(content))


# 不可变媒体按内容摘要复用请求视图：每次模型调用都会重新投影历史媒体，避免工具循环里反复读盘编码。
_ENCODED_LIMIT = 2 * max(MAX_IMAGE_DATA_URI_TOTAL_BYTES, MAX_AUDIO_DATA_URI_TOTAL_BYTES)
_encoded: OrderedDict[str, str] = OrderedDict()
_encoded_bytes = 0


async def _encoded_media(
    reader: ArtifactRead,
    ref: AttachmentRef,
    *,
    max_bytes: int,
    cache_key: str,
    encoder: Callable[[bytes], str],
) -> str:
    # 1. 命中也照常取得并关闭租约：附件存在与读取授权仍由 owner 判定，只省去读字节与编码。
    try:
        lease = await reader.acquire(ref)
        try:
            cached = _encoded.get(cache_key)
            if cached is not None:
                _encoded.move_to_end(cache_key)
                return cached
            raw = await lease.read_bytes(max_bytes=max_bytes)
        finally:
            await lease.aclose()
    except (OSError, ValueError) as error:
        raise ValueError(_ARTIFACT_UNAVAILABLE) from error
    # 2. 并发首次使用同一媒体时各自编码，结果相同；不共享在途任务，取消语义与原来一致。
    uri, digest = await asyncio.to_thread(_encode_and_digest, raw, encoder)
    del raw
    _remember(cache_key, uri, digest, ref.sha256)
    return uri


def _encode_and_digest(raw: bytes, encoder: Callable[[bytes], str]) -> tuple[str, str]:
    return encoder(raw), hashlib.sha256(raw).hexdigest()


# 3. 只缓存实际字节摘要与引用一致的结果；按总字节淘汰最久未用的条目。
def _remember(key: str, uri: str, digest: str, expected_sha256: str) -> None:
    global _encoded_bytes
    if digest != expected_sha256 or len(uri) > _ENCODED_LIMIT or key in _encoded:
        return
    _encoded[key] = uri
    _encoded_bytes += len(uri)
    while _encoded_bytes > _ENCODED_LIMIT:
        _, evicted = _encoded.popitem(last=False)
        _encoded_bytes -= len(evicted)


def render_content(
    part: ContentPart,
    *,
    artifacts: Mapping[str, tuple[Mapping[str, Any], ...]],
    read_message: Callable[[str], Message | None] | None = None,
) -> tuple[Mapping[str, Any], ...]:
    """基础正文与附件按协议投影；其余已声明内容作为带 kind 的低信任数据。"""
    if part.kind == "text":
        return ({"type": "text", "text": part.value},)
    if part.kind == "artifact_ref":
        return artifacts[cast(str, part.value)]
    if part.kind in {"model.selection", "tool.selection", "context.summary", "context.notice", "compaction.boundary", "history.record", "history.turn_input"}:
        return ()
    if part.kind == "reply_ref":
        if read_message is None:
            raise RuntimeError("回复引用投影需要当前 Session 的消息读取口")
        target = read_message(cast(str, part.value))
        text = None if target is None or isinstance(target.body, Control) else "\n".join(
            cast(str, item.value) for item in target.body.parts
            if not isinstance(item, ToolCall) and item.kind == "text"
        )
        return ({"type": "text", "text": json.dumps(
            {"reply_to": part.value, "quoted_text": text, "available": target is not None},
            ensure_ascii=False,
        )},)
    if part.kind == "model.facts":
        raise ValueError("model.facts 必须由 Model replay owner 单独处理")

    def render_static() -> tuple[Mapping[str, Any], ...]:
        text = json.dumps({"kind": part.kind, "value": json_value(part.value)}, ensure_ascii=False)
        return (cast(Mapping[str, Any], freeze_json({"type": "text", "text": text})),)

    # The same frozen payload can appear under different declared kinds.
    return frozen_memo(part.value, f"models.render_content:{part.kind}", render_static)


class ContentOwner:
    """模型正文与附件解释使用原函数，权限由传入的只读端口限定。"""

    filter_replay_attachments = staticmethod(filter_replay_attachments)
    load_artifacts = staticmethod(load_artifacts)
    render = staticmethod(render_content)

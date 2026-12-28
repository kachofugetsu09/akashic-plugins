"""正文内联图文混排协议与原图导入工具。"""
from __future__ import annotations

import re
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from agent.plugin_composition import Context
from core.common.file_io import run_file_io
from plugins.content.contract import CONTENT, DISPLAY_ARTIFACTS_KEY, Reference, TextSource
from plugins.context.contract import MATERIALS_V4, hidden_indexes
from plugins.host_execution.contract import FILES, FileError
from plugins.ledger.contract import (
    ARTIFACT_IMPORT,
    ARTIFACT_READ,
    MESSAGE_CATALOG,
    AttachmentKind,
    AttachmentRef,
    ContentPart,
    Input,
    MAX_IMAGE_FILE_BYTES,
    MAX_IMAGE_PIXELS,
    Message,
    ToolResult,
    detect_supported_image_mime,
    json_value,
)
from plugins.models.contract import rejected_segments
from plugins.tools.contract import TOOLS, CallSource, Result
from plugins.working_directory.contract import WORKING_DIRECTORY

api_version = 3
name = "inline_media"
version = "1.0.0"
desc = "正文内联图文混排与高清原图导入"
inject = (CONTENT, MATERIALS_V4, MESSAGE_CATALOG, TOOLS, FILES, ARTIFACT_IMPORT, ARTIFACT_READ)

_INLINE_IMAGE_PATTERN = re.compile(r"!\[([^\]\r\n]*)\]\(artifact://(img-[0-9]+-[0-9]+)\)")
_MAX_REMINDER_IMAGES = 24
_PROMPT = (
    "当你需要在回复正文中穿插展示图片（如「讲解 A → 图 1 → 讲解 B → 图 2」）时，"
    "请在段落之间单独一行写 `![简要说明](artifact://<句柄>)`，"
    "句柄取自工具结果或本轮可用图片列表（格式 `img-<序号>-<下标>`）。"
    "若要展示本地磁盘图片且保留高清原图、透明背景或动画 GIF，先调用 `import_image` 导入后再引用；"
    "不要在正文里直接写本地文件路径作为图片地址。"
)


_IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}


def _detect_image_mime(head: bytes) -> str | None:
    mime = detect_supported_image_mime(head)
    return mime if mime in _IMAGE_TYPES else None


def _check_size(size: int) -> None:
    if size <= 0:
        raise ValueError("图片文件为空")
    if size > MAX_IMAGE_FILE_BYTES:
        raise ValueError(f"图片超过单张上限（{size} > {MAX_IMAGE_FILE_BYTES} 字节）")


def _verify_image(source: Path | BytesIO) -> None:
    from PIL import Image

    try:
        with Image.open(source, formats=("PNG", "JPEG", "WEBP", "GIF")) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise ValueError("图片像素超过上限")
            image.verify()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning, SyntaxError, OSError) as error:
        raise ValueError("图片已损坏或尺寸过大") from error


class _ImportImageTool:
    idempotent = True
    description = (
        "将本地图片（或 HTTP/HTTPS 图片链接）按原字节导入为会话图片附件，"
        "保留高清分辨率、透明 PNG 与动画 GIF，返回后可在正文用 `![说明](artifact://img-...)` 内联展示。"
    )
    parameters: Mapping[str, object] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "图片文件路径（绝对路径或相对当前工作目录）或 HTTP/HTTPS 图片地址。",
            },
        },
        "required": ["path"],
        "additionalProperties": False,
    }
    schema = parameters

    def __init__(self, ctx: Context) -> None:
        self._ctx = ctx

    async def prepare(
        self, arguments: Mapping[str, object], source: CallSource | None = None,
    ) -> Mapping[str, object] | str:
        raw = cast(dict[str, Any], json_value(arguments))
        path = raw.get("path")
        if not isinstance(path, str) or not path.strip():
            return "path 必须是非空字符串"
        target = path.strip()
        if target.lower().startswith(("http://", "https://")):
            scheme, rest = target.split(":", 1)
            return {"path": f"{scheme.lower()}:{rest}"}
        with self._ctx.borrow(WORKING_DIRECTORY) as directories:
            if directories is not None:
                session_id = source.messages[-1].session_id if source and source.messages else None
                try:
                    resolved, _ = await directories.resolve_target(
                        session_id, target, legacy_base=str(self._ctx.runtime.workspace),
                    )
                except ValueError as error:
                    return str(error)
                return {"path": resolved}
        return {"path": target}

    async def invoke(self, key: str, arguments: Mapping[str, object]) -> Result:
        _ = key
        raw = cast(dict[str, Any], json_value(arguments))
        path = str(raw["path"])
        try:
            remote = path.startswith(("http://", "https://"))
            if remote:
                ref = await self._ctx.require(ARTIFACT_IMPORT).import_source(path, AttachmentKind.IMAGE)
            else:
                ref = await self._import_local(path)
            # 远程服务可能以 200 返回错误页；账本会将签名不符的内容降级为普通文件。
            _check_size(ref.size_bytes)
            if ref.kind is not AttachmentKind.IMAGE or ref.media_type not in _IMAGE_TYPES:
                raise ValueError("仅支持 PNG/JPEG/WebP/GIF 图片")
            if remote:
                lease = await self._ctx.require(ARTIFACT_READ).acquire(ref)
                try:
                    image_bytes = await lease.read_bytes(max_bytes=MAX_IMAGE_FILE_BYTES)
                    await run_file_io(lambda: _verify_image(BytesIO(image_bytes)))
                finally:
                    await lease.aclose()
        except (OSError, ValueError, RuntimeError) as error:
            return Result("error", (ContentPart("text", f"导入图片失败：{error}"),))
        label = ref.filename or "图片"
        return Result("success", (
            ContentPart("text", f"[已导入原图 {label}（{ref.size_bytes} 字节，{ref.media_type}），可用本轮图片句柄内联展示]"),
            ContentPart("artifact_ref", ref.artifact_id),
        ))

    async def _import_local(self, path: str) -> AttachmentRef:
        async with self._ctx.require(FILES).bytes() as reader:
            chunk = await reader.read(path)
            if isinstance(chunk, FileError):
                raise ValueError(chunk.text)
            size, version, filename = chunk.size, chunk.version, chunk.filename
            _check_size(size)
            if not filename or Path(filename).name != filename or filename in {".", ".."} or "\\" in filename:
                raise ValueError("图片文件名无效")
            if _detect_image_mime(chunk.data[:16]) is None:
                raise ValueError("仅支持 PNG/JPEG/WebP/GIF 图片")
            with TemporaryDirectory(prefix="akashic-inline-image-") as folder:
                target = Path(folder) / filename
                offset = 0
                with target.open("xb") as output:
                    while True:
                        if (chunk.version != version or chunk.size != size or chunk.filename != filename
                                or len(chunk.data) > size - offset):
                            raise ValueError("读取图片期间文件已变化，请重试")
                        if not chunk.data:
                            raise ValueError("图片读取不完整")
                        data = chunk.data
                        offset += await run_file_io(lambda data=data: output.write(data))
                        if offset == size:
                            break
                        chunk = await reader.read(path, offset=offset, version=version)
                        if isinstance(chunk, FileError):
                            raise ValueError(chunk.text)
                await run_file_io(lambda: _verify_image(target))
                return await self._ctx.require(ARTIFACT_IMPORT).import_source(str(target), AttachmentKind.IMAGE)

    async def query(self, key: str) -> Result | None:
        _ = key
        return None


async def _decode_inline_media(
    source: TextSource, references: Sequence[Reference],
) -> tuple[tuple[dict[str, object], ...], Mapping[str, object]]:
    matches = tuple(source.matches(_INLINE_IMAGE_PATTERN))
    if not matches:
        return (), {}
    resolved = {
        item.ref: item.resolved_ref
        for item in references
        if item.ref.startswith("img-") and item.resolved_ref is not None
    }
    spans: list[dict[str, object]] = []
    display_artifacts: list[dict[str, str]] = []
    for match in matches:
        start = match.start()
        while start and source.text[start - 1] == "\\":
            start -= 1
        if (match.start() - start) % 2:
            continue
        alt = match.group(1).strip()
        handle = match.group(2)
        artifact_id = resolved.get(handle)
        if artifact_id is None:
            fallback = f"[图片不可用：{alt or handle}]"
            spans.append({
                "start": match.start(),
                "end": match.end(),
                "parts": (ContentPart("text", fallback),),
            })
            continue
        spans.append({
            "start": match.start(),
            "end": match.end(),
            "parts": (ContentPart("artifact_ref", artifact_id),),
        })
        entry: dict[str, str] = {"artifact_id": artifact_id}
        if alt:
            entry["alt"] = alt
        display_artifacts.append(entry)
    metadata: dict[str, object] = {}
    if display_artifacts:
        metadata[DISPLAY_ARTIFACTS_KEY] = display_artifacts
    return tuple(spans), metadata


async def apply(ctx: Context) -> None:
    catalog = ctx.require(MESSAGE_CATALOG)

    async def prepare_materials(snapshot: tuple[Message, ...], source: str) -> dict[str, object]:
        if not snapshot:
            return {}
        session_id = snapshot[-1].session_id
        hidden = hidden_indexes(snapshot, source)
        rejected = rejected_segments(snapshot)
        candidate_messages = tuple(
            msg for index, msg in enumerate(snapshot)
            if index not in hidden and msg.session_id == session_id
            and isinstance(msg.body, (ToolResult, Input))
            and msg.message_id not in rejected
            and (not isinstance(msg.body, ToolResult) or msg.body.call_ref.message_id not in rejected)
            and any(isinstance(part, ContentPart) and part.kind == "artifact_ref" for part in msg.body.parts)
        )
        if not candidate_messages:
            return {}
        reader = catalog.reader(session_id)
        identities = tuple(msg.message_id for msg in candidate_messages)
        attachments = await run_file_io(lambda: reader.attachments_for(identities))
        images_by_id = {
            ref.artifact_id: ref for ref in attachments if ref.kind is AttachmentKind.IMAGE
        }
        if not images_by_id:
            return {}

        references: list[dict[str, str]] = []
        # 实时提醒附在已有 user 行。只列出最近一次输入时已有的图片，
        # 后续工具的新句柄随结果投影，不能让每次读图都改写之前的请求。
        last_input = next((
            snapshot[i].seq for i in range(len(snapshot) - 1, -1, -1)
            if i not in hidden and isinstance(snapshot[i].body, Input) and snapshot[i].message_id not in rejected
        ), -1)
        latest_by_artifact: dict[str, tuple[str, str]] = {}
        for msg in candidate_messages:
            for part_index, part in enumerate(msg.body.parts):
                if not isinstance(part, ContentPart) or part.kind != "artifact_ref":
                    continue
                art_id = str(part.value)
                ref = images_by_id.get(art_id)
                if ref is None:
                    continue
                handle = f"img-{msg.seq}-{part_index}"
                references.append({"ref": handle, "resolved_ref": art_id})
                if msg.seq > last_input:
                    continue
                label = ref.filename or "图片"
                _ = latest_by_artifact.pop(art_id, None)
                latest_by_artifact[art_id] = (handle, label)

        if not latest_by_artifact:
            return {"references": tuple(references)}
        recent = list(latest_by_artifact.values())[-_MAX_REMINDER_IMAGES:]
        lines = [
            "当前对话中可内联展示的图片句柄（在正文段落间写 `![说明](artifact://<句柄>)` 即可展示）：",
            *(f"- {handle}  {label}" for handle, label in recent),
        ]
        return {
            "references": tuple(references),
            "reminders": ({
                "name": "available-images",
                "text": "\n".join(lines),
                "priority": 40,
                "replay": False,
            },),
        }

    _ = await ctx.require(MATERIALS_V4).register(
        ctx, name="inline-media", kind="context", prepare=prepare_materials,
    )
    _ = await ctx.require(CONTENT).register(
        ctx,
        {
            "name": "inline_media",
            "prompt": _PROMPT,
            "content": {},
            "decode": _decode_inline_media,
        },
    )
    tools = ctx.require(TOOLS)
    _ = await tools.declare_group(ctx, always_on=True, description=desc)

    @asynccontextmanager
    async def open_import_image(_state: Mapping[str, object]) -> AsyncIterator[_ImportImageTool]:
        yield _ImportImageTool(ctx)

    _ = await tools.register(
        ctx,
        name="import_image",
        idempotent=_ImportImageTool.idempotent,
        description=_ImportImageTool.description,
        parameters=_ImportImageTool.parameters,
        open=open_import_image,
        icon="image",
    )

"""正文内联图文混排协议与原图导入工具。"""
from __future__ import annotations

import re
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from agent.plugin_composition import Context
from core.common.file_io import run_file_io
from plugins.content.contract import CONTENT, DISPLAY_ARTIFACTS_KEY, Reference, TextSource
from plugins.context.contract import MATERIALS_V4
from plugins.host_execution.contract import FILES, FileError
from plugins.ledger.contract import (
    ARTIFACT_IMPORT,
    MESSAGE_CATALOG,
    AttachmentKind,
    ContentPart,
    Input,
    MAX_IMAGE_FILE_BYTES,
    Message,
    ToolResult,
    json_value,
)
from plugins.tools.contract import TOOLS, CallSource, Result
from plugins.working_directory.contract import WORKING_DIRECTORY

api_version = 3
name = "inline_media"
version = "1.0.0"
desc = "正文内联图文混排与高清原图导入"
inject = (CONTENT, MATERIALS_V4, MESSAGE_CATALOG, TOOLS, FILES, ARTIFACT_IMPORT)

_INLINE_IMAGE_PATTERN = re.compile(r"!\[([^\]]*)\]\(artifact://(img-\d+-\d+)\)")
_MAX_REMINDER_IMAGES = 24
_PROMPT = (
    "当你需要在回复正文中穿插展示图片（如「讲解 A → 图 1 → 讲解 B → 图 2」）时，"
    "请在段落之间单独一行写 `![简要说明](artifact://<句柄>)`，"
    "句柄取自本轮可用图片列表（格式 `img-<序号>-<下标>`）。"
    "若要展示本地磁盘图片且保留高清原图、透明背景或动画 GIF，先调用 `import_image` 导入后再引用；"
    "不要在正文里直接写本地文件路径作为图片地址。"
)


def _detect_image_mime(head: bytes) -> str | None:
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None


class _ImportImageTool:
    idempotent = True
    name = "import_image"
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
        if target.startswith(("http://", "https://")):
            return {"path": target}
        with self._ctx.borrow(WORKING_DIRECTORY) as directories:
            if directories is not None:
                session_id = None if source is None else source.messages[-1].session_id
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
        importer = self._ctx.require(ARTIFACT_IMPORT)
        if path.startswith(("http://", "https://")):
            try:
                ref = await importer.import_source(path, AttachmentKind.IMAGE)
            except (OSError, ValueError, RuntimeError) as error:
                return Result("error", (ContentPart("text", f"导入图片失败：{error}"),))
            label = ref.filename or "image"
            return Result(
                "success",
                (
                    ContentPart("text", f"[已导入图片 {label}（{ref.size_bytes} 字节），可在正文用 artifact:// 句柄内联展示]"),
                    ContentPart("artifact_ref", ref.artifact_id),
                ),
            )

        async with self._ctx.require(FILES).bytes() as reader:
            chunk = await reader.read(path)
            if isinstance(chunk, FileError):
                return Result("error", (ContentPart("text", chunk.text),))
            if chunk.size <= 0:
                return Result("error", (ContentPart("text", "图片文件为空"),))
            if chunk.size > MAX_IMAGE_FILE_BYTES:
                return Result(
                    "error",
                    (ContentPart("text", f"图片超过单张上限（{chunk.size} > {MAX_IMAGE_FILE_BYTES} 字节）"),),
                )
            mime = _detect_image_mime(chunk.data[:16])
            if mime is None:
                return Result(
                    "error",
                    (ContentPart("text", f"文件 {chunk.filename} 不是受支持的图片格式（仅支持 PNG/JPEG/WebP/GIF）"),),
                )
            with TemporaryDirectory(prefix="akashic-inline-image-") as folder:
                target = Path(folder) / chunk.filename
                version_id, size = chunk.version, chunk.size
                offset = 0
                with target.open("wb") as output:
                    while True:
                        if chunk.version != version_id or chunk.size != size or len(chunk.data) > size - offset:
                            return Result("error", (ContentPart("text", "读取图片期间文件已变化，请重试"),))
                        data = chunk.data
                        await run_file_io(lambda data=data: output.write(data))
                        offset += len(data)
                        if offset >= size or not data:
                            break
                        next_chunk = await reader.read(path, offset=offset, version=version_id)
                        if isinstance(next_chunk, FileError):
                            return Result("error", (ContentPart("text", next_chunk.text),))
                        chunk = next_chunk
                if offset != size:
                    return Result("error", (ContentPart("text", "图片读取不完整"),))
                ref = await importer.import_source(str(target), AttachmentKind.IMAGE)
        return Result(
            "success",
            (
                ContentPart("text", f"[已导入原图 {chunk.filename}（{ref.size_bytes} 字节，{mime}），可在正文用 artifact:// 句柄内联展示]"),
                ContentPart("artifact_ref", ref.artifact_id),
            ),
        )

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

    async def prepare_materials(snapshot: tuple[Message, ...], _source: str) -> dict[str, object]:
        if not snapshot:
            return {}
        session_id = snapshot[-1].session_id
        candidate_messages = tuple(
            msg for msg in snapshot
            if isinstance(msg.body, (ToolResult, Input))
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
                label = ref.filename or "图片"
                latest_by_artifact[art_id] = (handle, label)

        if not references:
            return {}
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
        name=_ImportImageTool.name,
        description=_ImportImageTool.description,
        parameters=_ImportImageTool.parameters,
        open=open_import_image,
        icon="image",
    )

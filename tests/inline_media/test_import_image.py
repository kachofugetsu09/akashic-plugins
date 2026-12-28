"""从实际工具 binding 到附件回放和正文解码。"""
from contextlib import asynccontextmanager, closing
from hashlib import sha256
from io import BytesIO

from PIL import Image

import pytest

from agent.plugin_composition import CompositionRoot, PluginRuntime
from agent.plugin_composition.tasks import TASKS, PluginTasks
from plugins.content import plugin as content
from plugins.context.contract import MATERIALS_V4
from plugins.context.materials import ContextMaterials
from plugins.host_execution.contract import FILES, FILE_CHUNK_BYTES, FileChunk
from plugins.inline_media import plugin
from plugins.ledger.artifact_store import ArtifactStore
from plugins.ledger.attachment_import import ChannelOutboundAttachmentImporter
from plugins.ledger.attachments import ChannelAttachmentArtifactStore
from plugins.ledger.bindings import Bindings
from plugins.ledger.contract import (
    ARTIFACT_IMPORT, ARTIFACT_READ, MESSAGE_CATALOG, CallRef, ContentPart, Input, Output, ToolCall, ToolResult,
)
from plugins.ledger.log import MessageLog
from plugins.tools.contract import TOOLS
from plugins.tools.plugin import ToolCatalog, open_tool


def picture(fmt):
    buf = BytesIO()
    Image.new("RGBA", (600, 600)).save(buf, format=fmt, compress_level=0)
    return buf.getvalue()


class Files:
    data = picture("PNG")
    filename = "sample.png"
    version = "v1"

    @asynccontextmanager
    async def bytes(self):
        yield self

    async def read(self, path, *, offset=0, version=None):
        assert path == "/sample.png"
        assert version == ("v1" if offset else None)
        return FileChunk(self.data[offset:offset + FILE_CHUNK_BYTES], self.filename,
                         len(self.data), self.version if offset else "v1")


@asynccontextmanager
async def mounted(tmp_path):
    root = CompositionRoot("inline-test")
    tasks = PluginTasks()
    files = Files()
    path = tmp_path / "sessions.db"
    with closing(MessageLog(path)) as log, closing(ArtifactStore(path)) as metadata:
        store = ChannelAttachmentArtifactStore(workspace=tmp_path, metadata_store=metadata)
        importer = ChannelOutboundAttachmentImporter(store)

        async def services(ctx):
            await ctx.provide(TOOLS, ToolCatalog(ctx, ctx.require(TASKS).open(ctx)))
            await ctx.provide(MATERIALS_V4, ContextMaterials(ctx, prompt_sources={}))
            await ctx.provide(MESSAGE_CATALOG, log)
            await ctx.provide(FILES, files)
            await ctx.provide(ARTIFACT_IMPORT, importer)
            await ctx.provide(ARTIFACT_READ, store)

        async def mount(name, apply, inject):
            runtime = PluginRuntime(name, "v1", tmp_path, tmp_path / name, tmp_path, {})
            await root.mount(apply, name=name, inject=inject, runtime=runtime)

        try:
            await root.context.provide(TASKS, tasks)
            await mount("services", services, (TASKS,))
            await mount("content@release", content.apply, content.inject)
            await mount("inline_media@release", plugin.apply, plugin.inject)
            catalog = root.context.require(TOOLS)
            bindings = Bindings(log, root.context)
            binding = await catalog.bind_scoped(catalog._all_view().select("import_image"), bindings)
            async with open_tool(bindings, binding) as tool:
                yield root.context, log, binding, tool, files, importer
        finally:
            await tasks.close()
            await root.dispose()


@pytest.mark.asyncio
async def test_open_invoke_and_replay(tmp_path):
    async with mounted(tmp_path) as resources:
        ctx, log, binding, tool, files, _ = resources
        assert len(files.data) > FILE_CHUNK_BYTES
        assert tool.idempotent
        args = await tool.prepare({"path": "/sample.png"})
        assert args == {"path": "/sample.png"}
        result = await tool.invoke("key", args)
        assert result.outcome == "success"
        async with ctx.require(content.CONTENT).bind() as view:
            output = log.writer("s", source="conversation", author="assistant", body_types=(Output,),
                                content=view.checks, check_call=lambda call: None, check_metadata=view.check_metadata)
            output.append("call", Output((ToolCall(binding, args),), "continue"))
            call = CallRef("call", 0)
            writer = log.writer("s", source="conversation", author="tool", body_types=(ToolResult,),
                                content=view.checks, call_ref=call)
            message = writer.append("result", ToolResult(call, result.outcome, result.parts))
            reader = log.reader("s")
            ref, = reader.attachments("result")
            assert ref.sha256 == sha256(files.data).hexdigest()
            async with ctx.require(MATERIALS_V4).bind() as materials:
                prepared = await materials.prepare(reader.snapshot(), "conversation")
            handle = f"img-{message.seq}-1"
            assert not prepared["reminders"]
            parts, meta = await view.decode(
                f"<partial_answer>\n讲解\n![原图](artifact://{handle})", prepared["references"])
            assert parts == (ContentPart("text", "讲解\n"), ContentPart("artifact_ref", ref.artifact_id))
            assert meta["content"]["reply_presentation"]["phase"] == "partial_answer"
            assert meta["inline_media@release"]["display_artifacts"][0]["artifact_id"] == ref.artifact_id
            published = output.append("published", Output((*parts, ToolCall(binding, args)), "continue"),
                                      metadata=meta)
            assert reader.get("published") == published
            assert reader.attachments("published") == (ref,)
            inputs = log.writer("s", source="conversation", author="user", body_types=(Input,), content=view.checks)
            inputs.append("follow-up", Input((ContentPart("text", "再展示一次"),)))
            async with ctx.require(MATERIALS_V4).bind() as materials:
                follow_up = await materials.prepare(reader.snapshot(), "conversation")
            reminder, = follow_up["reminders"]
            assert handle in reminder["text"] and reminder["replay"] is False


@pytest.mark.parametrize("case", ["empty", "over-limit", "version", "filename", "invalid", "short-read", "io"])
@pytest.mark.asyncio
async def test_import_failures_return_no_artifact(tmp_path, case, monkeypatch):
    from plugins.ledger.contract import MAX_IMAGE_FILE_BYTES

    async with mounted(tmp_path) as (_, _, _, tool, files, importer):
        if case == "empty":
            files.data = b""
        elif case == "over-limit":
            files.data = files.data + bytes(MAX_IMAGE_FILE_BYTES)
        elif case == "version":
            files.version = "v2"
        elif case == "filename":
            files.filename = "../outside.png"
        elif case == "invalid":
            files.data = b"not a png"
        elif case == "short-read":
            read = files.read

            async def short(path, **kwargs):
                if kwargs.get("offset"):
                    return FileChunk(b"", files.filename, len(files.data), files.version)
                return await read(path, **kwargs)

            monkeypatch.setattr(files, "read", short)
        else:
            async def fail(*args):
                raise OSError("disk full")

            monkeypatch.setattr(importer, "import_source", fail)
        result = await tool.invoke("key", {"path": "/sample.png"})
        assert result.outcome == "error"
        assert [part.kind for part in result.parts] == ["text"]
        assert not (tmp_path / "outside.png").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("data,expected", [(picture("GIF"), "success"), (b"<html>", "error"), (b"GIF89a", "error")])
async def test_url_uses_ledger_snapshot_and_verified_kind(tmp_path, monkeypatch, data, expected):
    from plugins.ledger import attachment_import
    from plugins.ledger.remote_media import RemoteMediaSnapshot

    async def snapshot(source, store, *, max_bytes):
        assert source == "https://example.org/File"
        path = store.root / "remote.gif"
        path.write_bytes(data)
        return RemoteMediaSnapshot(path, path.name, "image/gif", len(data), sha256(data).hexdigest())

    monkeypatch.setattr(attachment_import, "snapshot_remote_media", snapshot)
    async with mounted(tmp_path) as (_, _, _, tool, _, _):
        args = await tool.prepare({"path": " HTTPS://example.org/File "})
        result = await tool.invoke("key", args)
        assert result.outcome == expected
        assert (result.parts[-1].kind == "artifact_ref") == (expected == "success")


@pytest.mark.asyncio
async def test_telegram_reads_merged_artifacts_in_original_order(tmp_path):
    from plugins.ledger.contract import ContentReferences, with_truncated_head
    from plugins.telegram_sender.sender import File, read_content

    async with mounted(tmp_path) as (ctx, log, _, tool, files, _):
        result = await tool.invoke("key", {"path": "/sample.png"})
        image = result.parts[1]
        async with ctx.require(content.CONTENT).bind() as view:
            writer = log.writer("s", source="conversation", author="assistant", body_types=(Output,),
                                content={**view.checks, "model.facts": lambda part: ContentReferences()})
            writer.append("head", Output((ContentPart("text", "A"), image,
                                          ContentPart("model.facts", {"generation_rejection": "length"})), "continue"))
            ending = writer.append("tail", Output((ContentPart("text", "B"),), "complete"))
            merged = with_truncated_head(log.reader("s"), ending)
            parts = await read_content(merged, log, ctx.require(ARTIFACT_READ))
            assert parts == ("A", File(log.reader("s").attachments("head")[0], files.data), "B")

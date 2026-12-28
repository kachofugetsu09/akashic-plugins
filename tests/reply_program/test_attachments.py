"""用真实附件和有序消息关系验证回复材料。"""
from contextlib import closing
from datetime import UTC, datetime

import pytest

from plugins.content.api import check_artifact
from plugins.ledger.artifact_services import ArtifactRead
from plugins.ledger.artifact_store import ArtifactStore
from plugins.ledger.attachments import ChannelAttachmentArtifactStore
from plugins.ledger.contract import AttachmentKind, CallRef, ContentPart, Input, Message, Output, ToolCall, ToolResult
from plugins.ledger.log import MessageLog
from plugins.models.content import load_artifacts, render_content
from plugins.models.contract import RenderedContent
from plugins.reply_program.program import _attachment_candidates, _with_image_handles


def test_handle_requires_matching_reference_and_respects_content_view():
    body = ToolResult(CallRef("call", 0), "success", (ContentPart("artifact_ref", "image"),))
    result = Message(message_id="r", session_id="s", seq=3, recorded_at=datetime.now(UTC),
                     author="tool", source="conversation", body=body, metadata={})

    def unexpected(part):
        raise AssertionError("未匹配或已由其他视图接管的附件不应重新读取")

    for refs in ({}, {"img-3-0": "other"}, {"img-2-0": "image"}):
        assert _with_image_handles(None, unexpected, refs)(result, 0) is None
    replacement = RenderedContent(({"type": "text", "text": "替代内容"},))
    transform = _with_image_handles(lambda *_: replacement, unexpected, {"img-3-0": "image"})
    assert transform(result, 0) is replacement


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [Input, Output, ToolResult])
async def test_visible_artifact_reaches_rendered_content(tmp_path, kind):
    path = tmp_path / "sessions.db"
    with closing(MessageLog(path)) as log, closing(ArtifactStore(path)) as metadata:
        store = ChannelAttachmentArtifactStore(workspace=tmp_path, metadata_store=metadata)
        ref = await store.import_bytes(b"attachment payload", kind=AttachmentKind.FILE,
                                       filename="file.txt", media_type="text/plain")
        part = ContentPart("artifact_ref", ref.artifact_id)
        parts = (part, part)
        call = None
        if kind is ToolResult:
            log.save_binding("tool", {"target": "example"})
            assistant = log.writer("s", source="conversation", author="assistant", body_types=(Output,),
                                   content={}, check_call=lambda item: None)
            assistant.append("call", Output((ToolCall("tool", {}),), "continue"))
            call = CallRef("call", 0)
            body = ToolResult(call, "success", parts)
        elif kind is Output:
            body = Output(parts, "complete")
        else:
            body = Input(parts)
        writer = log.writer("s", source="conversation", author="test", body_types=(kind,),
                            content={"artifact_ref": check_artifact}, call_ref=call)
        writer.append("attached", body)
        reader = log.reader("s")
        messages = reader.snapshot()
        assert not _attachment_candidates(messages, {"attached"}, ())
        kept = ("attached",) if kind is Input else ()
        ids = _attachment_candidates(messages, set(kept), kept)
        refs = reader.attachments_for(ids)
        assert refs == (ref, ref)
        artifacts = await load_artifacts(ArtifactRead(store.acquire), refs, accepts_images=False,
                                         current_artifact_ids=frozenset(r.artifact_id for r in reader.attachments_for(kept)))
        assert "attachment payload" in str(render_content(part, artifacts=artifacts))

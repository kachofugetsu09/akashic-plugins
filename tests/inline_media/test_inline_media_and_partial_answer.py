"""测试正文内联图文混排、预算去重、截断续写保图与 partial_answer 协议。"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from plugins.content.contract import (
    DISPLAY_ARTIFACTS_KEY,
    Reference,
    TextSource,
    display_artifact_alts,
    display_artifact_ids,
    is_partial_answer,
    is_published_output,
)
from plugins.content.plugin import _decode_reply_presentation, _literal_ranges
from plugins.delivery_policy.plugin import _visible_origin
from plugins.inline_media.plugin import _decode_inline_media, _detect_image_mime
from plugins.ledger.contract import (
    AttachmentKind,
    AttachmentRef,
    ContentPart,
    Input,
    Message,
    Output,
    ToolCall,
    ToolResult,
    CallRef,
    with_truncated_head,
)
from plugins.models.content import filter_replay_attachments


def _msg(
    message_id: str,
    seq: int,
    body,
    *,
    metadata=None,
    source: str = "conversation",
    author: str = "assistant",
) -> Message:
    return Message(
        message_id=message_id,
        session_id="s1",
        seq=seq,
        recorded_at=datetime(2026, 12, 27, 15, 0, seq, tzinfo=timezone.utc),
        author=author,
        source=source,
        body=body,
        metadata=metadata or {},
    )


def _att(art_id: str, filename: str = "a.png", size: int = 1024) -> AttachmentRef:
    return AttachmentRef(
        artifact_id=art_id,
        kind=AttachmentKind.IMAGE,
        media_type="image/png",
        filename=filename,
        size_bytes=size,
        sha256="0" * 64,
    )


@pytest.mark.asyncio
async def test_inline_media_decode_interleaved_and_code_block_protection() -> None:
    text = (
        "讲解 A\n\n"
        "![分布图1](artifact://img-2-1)\n\n"
        "代码块里的示例不能解码：\n"
        "```markdown\n"
        "![示例](artifact://img-2-1)\n"
        "```\n\n"
        "讲解 B\n\n"
        "![分布图2](artifact://img-3-1)\n\n"
        "写错的句柄：![坏图](artifact://img-99-0)"
    )
    source = TextSource(text, _literal_ranges(text))
    refs = (
        Reference(ref="img-2-1", resolved_ref="art-1"),
        Reference(ref="img-3-1", resolved_ref="art-2"),
    )
    spans, meta = await _decode_inline_media(source, refs)
    assert len(spans) == 3
    assert spans[0]["parts"] == (ContentPart("artifact_ref", "art-1"),)
    assert spans[1]["parts"] == (ContentPart("artifact_ref", "art-2"),)
    assert spans[2]["parts"] == (ContentPart("text", "[图片不可用：坏图]"),)
    wrapped = {"inline_media@release": meta}
    assert display_artifact_ids(wrapped) == frozenset({"art-1", "art-2"})
    assert display_artifact_alts(wrapped) == {"art-1": "分布图1", "art-2": "分布图2"}


def test_filter_replay_attachments_dedups_display_refs() -> None:
    tr = _msg(
        "m2", 2,
        ToolResult(CallRef("m1", 0), "success", (ContentPart("text", "ok"), ContentPart("artifact_ref", "art-1"))),
        author="tool",
    )
    out = _msg(
        "m3", 3,
        Output((
            ContentPart("text", "看图"),
            ContentPart("artifact_ref", "art-1"),
            ContentPart("artifact_ref", "art-1"),
            ContentPart("artifact_ref", "art-meme"),
        ), "complete"),
        metadata={"inline_media@release": {DISPLAY_ARTIFACTS_KEY: [{"artifact_id": "art-1", "alt": "分布图"}]}},
    )
    refs = (_att("art-1"), _att("art-1"), _att("art-1"), _att("art-meme", "meme.png"))
    filtered = filter_replay_attachments((tr, out), refs)
    # ToolResult 里的 art-1 保留 1 份，Output 展示引用的 2 份 art-1 跳过，Meme 保留 1 份
    assert [r.artifact_id for r in filtered] == ["art-1", "art-meme"]

    # 若只有 Output 在窗口内，display art-1 彻底不占预算
    filtered_output_only = filter_replay_attachments((out,), (_att("art-1"), _att("art-meme")))
    assert [r.artifact_id for r in filtered_output_only] == ["art-meme"]


def test_with_truncated_head_preserves_artifact_refs() -> None:
    m_in = _msg("m0", 0, Input((ContentPart("text", "画两张图"),)), author="user")
    m1 = _msg(
        "m1", 1,
        Output((
            ContentPart("text", "讲解 A"),
            ContentPart("artifact_ref", "art-1"),
            ContentPart("model.facts", {"generation_rejection": "length"}),
        ), "continue"),
    )
    m2 = _msg(
        "m2", 2,
        Output((
            ContentPart("text", "讲解 B"),
            ContentPart("artifact_ref", "art-2"),
        ), "complete"),
    )

    class FakeReader:
        def latest_input_seq(self, source: str, *, through_seq: int) -> int | None:
            return 0

        def scan(self, fn, *, source: str, through_seq: int, after_seq: int):
            return fn([m for m in (m_in, m1, m2) if after_seq < m.seq <= through_seq])

    merged = with_truncated_head(FakeReader(), m2)  # type: ignore[arg-type]
    assert isinstance(merged.body, Output)
    visible = [p for p in merged.body.parts if isinstance(p, ContentPart) and p.kind in {"text", "artifact_ref"}]
    assert visible == [
        ContentPart("text", "讲解 A"),
        ContentPart("artifact_ref", "art-1"),
        ContentPart("text", "讲解 B"),
        ContentPart("artifact_ref", "art-2"),
    ]


@pytest.mark.asyncio
async def test_partial_answer_protocol_and_delivery_routing() -> None:
    text = "<partial_answer>\n第一段讲解已完成。"
    source = TextSource(text, _literal_ranges(text))
    spans, meta = await _decode_reply_presentation(source, ())
    assert len(spans) == 1
    assert spans[0].parts == ()
    assert meta == {"reply_presentation": {"phase": "partial_answer"}}

    code_text = "```\n<partial_answer>\n```"
    code_spans, code_meta = await _decode_reply_presentation(TextSource(code_text, _literal_ranges(code_text)), ())
    assert code_spans == ()
    assert code_meta == {}

    m_in = _msg(
        "m0", 0,
        Input((ContentPart("channel.origin", {"channel": "telegram", "chat_id": "123"}), ContentPart("text", "分析"))),
        author="user",
    )
    m_partial = _msg(
        "m1", 1,
        Output((ContentPart("text", "第一段"), ToolCall("t1", {})), "continue"),
        metadata={"content@release": meta},
    )
    m_narration = _msg(
        "m2", 2,
        Output((ContentPart("text", "我去查一下"), ToolCall("t2", {})), "continue"),
    )
    assert is_partial_answer(m_partial)
    assert is_published_output(m_partial)
    assert not is_partial_answer(m_narration)
    assert not is_published_output(m_narration)

    class RouteReader:
        def latest_input(self, source: str, *, through_seq: int) -> Message | None:
            return m_in

    assert _visible_origin(RouteReader(), m_partial) == ("telegram", "123")  # type: ignore[arg-type]
    assert _visible_origin(RouteReader(), m_narration) is None  # type: ignore[arg-type]


def test_detect_image_mime() -> None:
    assert _detect_image_mime(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8) == "image/png"
    assert _detect_image_mime(b"\xff\xd8\xff\xe0" + b"\x00" * 8) == "image/jpeg"
    assert _detect_image_mime(b"RIFF\x00\x00\x00\x00WEBP") == "image/webp"
    assert _detect_image_mime(b"GIF89a" + b"\x00" * 8) == "image/gif"
    assert _detect_image_mime(b"not-an-image") is None

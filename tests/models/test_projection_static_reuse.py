"""Static projection reuse must respect current renderers and display evidence."""
import json

import pytest

from plugins.content.plugin import check_text
from plugins.conversation.plugin import check_origin
from plugins.ledger.contract import CallRef, ContentPart, ContentReferences, Control, Input, Output, ToolCall, ToolResult
from plugins.models.content import render_content
from plugins.models.contract import CONTENT_REJECTED_FAILURE, REJECTED_INPUT_NOTICE, RenderedContent
from tests.models.test_projection_turns import history as history


def channel_input(log):
    writer = log.writer("s", author="user", source="chat", body_types=(Input,),
                        content={"text": check_text, "channel.origin": check_origin})
    origin = ContentPart("channel.origin", {"channel": "test", "chat_id": "房间", "sender": "用户"})
    writer.append("channel", Input((origin, ContentPart("text", "你好"))))
    return log.reader("s").committed_snapshot()


def test_static_rows_and_origin_memo(history):
    log, _, append, create = history
    snapshot = channel_input(log)
    origin = snapshot[0].body.parts[0]
    blocks = render_content(origin, artifacts={})
    assert render_content(origin, artifacts={}) is blocks
    assert blocks[0]["text"] == json.dumps({"kind": "channel.origin", "value": origin.value}, ensure_ascii=False)
    with pytest.raises(TypeError):
        blocks[0]["text"] = "overwrite"
    other = ContentPart("other", origin.value)
    assert json.loads(render_content(other, artifacts={})[0]["text"])["kind"] == "other"
    append(1)
    snapshot = log.reader("s").committed_snapshot()
    first = create().render(snapshot, after_seq=-1)
    second = create().render(snapshot, after_seq=-1)
    assert all(a is b for a, b in zip(first.messages, second.messages, strict=True))
    assert first.content_refs == second.content_refs == (("channel", 1), ("i1", 0), ("o1", 0))
    assert first.messages[-1]["reasoning_content"] == "trace"


def test_renderer_called_once_per_part_and_preserves_order_and_types(history):
    log, _, _, create = history
    snapshot = channel_input(log)
    calls = []

    def render(part):
        calls.append(part.kind)
        if part.kind == "text":
            return ({"type": "text", "text": text},)
        return ({"type": "data", "nested": [fields]},)

    previous = None
    for fields, text in [
        ({"a": 1, "b": 2}, "one"), ({"b": 2, "a": 1}, "one"),
        ({"b": 2, "a": True}, "one"), ({"b": 2, "a": 1.0}, "one"),
        ({"b": 2, "a": 0.0}, "one"), ({"b": 2, "a": -0.0}, "one"),
        ({"b": 2, "a": -0.0}, "two"),
    ]:
        calls.clear()
        row = create(renderer=render).render(snapshot, after_seq=-1).messages[0]
        assert calls == ["channel.origin", "text"]
        assert row is not previous
        assert json.dumps(row["content"][0]["nested"][0]) == json.dumps(fields)
        assert row["content"][1]["text"] == text
        previous = row


def test_same_flattened_blocks_can_change_content_refs(history):
    log, _, _, create = history
    snapshot = channel_input(log)
    block = {"type": "text", "text": "你好"}
    for visible, expected in [("text", (("channel", 1),)), ("channel.origin", ()), ("text", (("channel", 1),))]:
        def render(part):
            return (block,) if part.kind == visible else ()

        request = create(renderer=render).render(snapshot, after_seq=-1)
        assert request.content_refs == expected
        assert request.messages[0]["content"] == (block,)


def test_external_references_recheck_availability(history):
    log, _, _, create = history
    channel_input(log)
    writer = log.writer("s", author="user", source="chat", body_types=(Input,),
                        content={k: lambda _: ContentReferences() for k in ("artifact_ref", "reply_ref")})
    writer.append("external", Input((ContentPart("artifact_ref", "file"), ContentPart("reply_ref", "channel"))))
    snapshot = log.reader("s").committed_snapshot()
    artifacts = {"file": ({"type": "text", "text": "preview"},)}
    target = snapshot[0]

    def render(part):
        return render_content(part, artifacts=artifacts, read_message=lambda _: target)

    def project():
        return create(renderer=render).render(snapshot, after_seq=-1).messages[-1]

    first = project()
    assert project() is first
    target = None
    assert json.loads(project()["content"][1]["text"])["available"] is False
    artifacts.clear()
    with pytest.raises(KeyError, match="file"):
        project()


def test_dynamic_visibility_and_rejection_override_cached_input(history):
    log, _, _, create = history
    snapshot = channel_input(log)
    first = create().render(snapshot, after_seq=-1)

    def prepare(*args):
        return lambda msg, i: RenderedContent(({"type": "text", "text": "restricted"},)) if i == 1 else None

    for kinds in (frozenset({"text"}), None):
        projected = create(prepare_content=prepare, dynamic_content_kinds=kinds).render(snapshot, after_seq=-1)
        assert projected.content_transformed and not projected.content_refs
        assert projected.messages[0]["content"][1]["text"] == "restricted"
    assert create().render(snapshot, after_seq=-1).messages == first.messages
    controls = log.writer("s", author="app", source="chat", body_types=(Control,), content={})
    controls.append("fail", Control("failure", 0, CONTENT_REJECTED_FAILURE))
    controls.append("abandon", Control("abandon", 0))
    for _ in range(2):
        request = create(renderer=lambda _: pytest.fail("hidden input")).render(
            log.reader("s").committed_snapshot(), after_seq=-1,
        )
        assert request.messages[0]["content"][0]["text"] == REJECTED_INPUT_NOTICE
        assert not request.content_refs


def test_tool_preview_follows_current_read_permission(history):
    log, _, _, create = history
    channel_input(log)
    log.save_binding("tool", {"target": "fixture"})
    outputs = log.writer("s", author="assistant", source="chat", body_types=(Output,),
                         content={}, check_call=lambda call: None)
    outputs.append("call", Output((ToolCall("tool", {}),), "continue"))
    ref = CallRef("call", 0)
    results = log.writer("s", author="tool", source="chat", body_types=(ToolResult,),
                         call_ref=ref, content={"text": check_text})
    results.append("result", ToolResult(ref, "success", (ContentPart("text", "x" * 5000),)))
    snapshot = log.reader("s").committed_snapshot()
    for allowed in (True, False, True):
        names = frozenset({"tool", "read_content"} if allowed else {"tool"})
        request = create(tool_names=names).render(snapshot, after_seq=-1)
        text = request.messages[-1]["content"][0]["text"]
        assert ("回读位置 read_content(" in text) is allowed
        assert ("当前工具目录没有 read_content" in text) is not allowed
        assert ("result", 0) not in request.content_refs

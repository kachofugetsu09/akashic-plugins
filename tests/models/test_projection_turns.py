"""跨回合复用不能越过账本、内容和模型边界。"""
from contextlib import closing
from dataclasses import replace
import sqlite3

import pytest

from plugins.content.plugin import check_text
from plugins.context.api import check_summary
from plugins.ledger.contract import CallRef, ContentPart, Control, Input, Output, ToolCall, ToolResult
from plugins.ledger.log import MessageLog
from plugins.models import contract
from plugins.models.content import render_content
from plugins.models.projection import ProjectionOwner, check_facts
from plugins.models.state import _BoundChat
from plugins.models.store import ModelsStore


class Estimator:
    max_tool_schemas = None

    async def complete(self, request) -> contract.LLMResponse:
        raise AssertionError("投影不能发起模型请求")

    def estimate_appended_message_tokens(self, messages):
        return self.estimate_context_tokens(messages)

    def estimate_context_tokens(self, messages, tools=()):
        return contract.estimate_tokens(messages, tools, chars_per_token=3)


@pytest.fixture
def history(tmp_path):
    """在真实调用账上结算每次输出，按提交顺序追加到消息账。"""
    with closing(MessageLog(tmp_path / "sessions.db")) as log, closing(
        ModelsStore(tmp_path / "models.db", tmp_path / "backup")
    ) as store:
        store.initialize()
        descriptor = contract.BoundModelDescriptor(
            "binding", "snapshot", 1, "m", "connection", "driver", "1", "auth", "model", "agent",
            None, contract.ModelCapabilities(context_window=10000), contract.CapabilitySources(), "digest",
        )
        inputs = log.writer("s", author="user", source="chat", body_types=(Input,), content={"text": check_text})
        outputs = log.writer("s", author="assistant", source="chat", body_types=(Output,),
                             content={"text": check_text, "model.facts": check_facts})

        def append(i, *, text=None, usage=None, estimated_input_tokens=None):
            inputs.append(f"i{i}", Input((ContentPart("text", text or f"input {i}"),)))
            call = store.start_call(descriptor, contract.ModelRequest(messages=()))
            store.finish_call(
                call, usage=usage, failure=None,
                estimated_input_tokens=estimated_input_tokens,
            )
            facts = ContentPart("model.facts", {
                "call_record_id": call, "tool_ids": {}, "thinking": "trace", "continuation": None,
            })
            outputs.append(f"o{i}", Output((ContentPart("text", f"output {i}"), facts), "complete"))
            return call

        owner = ProjectionOwner()

        def create(*, model=descriptor, renderer=None, tool_name=str, **options):
            return owner.create(
                _BoundChat(model, Estimator(), store), source="chat", read_call=store.read_call,
                tool_name=tool_name, check_summary=check_summary,
                render_content=renderer or (lambda part: render_content(part, artifacts={})), **options,
            )

        yield log, descriptor, append, create


def test_five_turns_share_only_stable_rows(history, monkeypatch):
    log, _, append, create = history
    reader = log.reader("s")
    measured = []
    measure = contract._measure_message

    def count(row):
        measured.append(row)
        return measure(row)

    monkeypatch.setattr(contract, "_measure_message", count)
    previous = ()
    for i in range(5):
        append(i)
        projection = create(keep_input_ids=(f"i{i}",))
        request = projection.render(reader.committed_snapshot(), after_seq=-1)
        assert all(old is new for old, new in zip(previous, request.messages, strict=False))
        assert projection.estimate(request) == sum(measure(row)[0] for row in request.messages) // 3
        assert len(measured) == 2 * (i + 1)
        previous = request.messages


def test_renderer_window_and_model_changes(history):
    log, descriptor, append, create = history
    append(0)
    snapshot = log.reader("s").committed_snapshot()
    first = create().render(snapshot, after_seq=-1, current_context="live")
    assert "live" in str(first.messages)
    changed = create(renderer=lambda part: ({"type": "text", "text": "changed"},))
    assert changed.render(snapshot, after_seq=-1).messages[0]["content"][0]["text"] == "changed"
    other = create(model=replace(descriptor, model="other")).render(snapshot, after_seq=-1)
    assert "reasoning_content" not in other.messages[1]
    assert "live" not in str(other.messages)
    assert len(create().render(snapshot, after_seq=-1, covered_message_ids=frozenset({"i0"})).messages) == 1
    assert len(create().render(snapshot, after_seq=0).messages) == 1
    kept = create(keep_input_ids=("i0",)).render(snapshot, after_seq=0)
    assert len(kept.messages) == 2
    assert len(create().render(log.reader("s").committed_snapshot(through_seq=0), after_seq=-1).messages) == 1


def test_dynamic_transform_and_abandon(history):
    log, _, append, create = history
    append(0)
    reader = log.reader("s")
    for text in ("first", "second"):
        def prepare(*args):
            return lambda message, index: contract.RenderedContent(({"type": "text", "text": text},))

        projection = create(prepare_content=prepare, dynamic_content_kinds=frozenset({"text"}))
        request = projection.render(reader.committed_snapshot(), after_seq=-1)
        assert request.content_transformed
        assert request.messages[0]["content"][0]["text"] == text
    controls = log.writer("s", author="app", source="chat", body_types=(Control,), content={})
    controls.append("abandon", Control("abandon", 1))
    assert not create().render(reader.committed_snapshot(), after_seq=-1).content_transformed


def test_external_receipt_change_invalidates_projection(history, tmp_path):
    log, _, append, create = history
    call = append(0)
    snapshot = log.reader("s").committed_snapshot()
    create().render(snapshot, after_seq=-1)
    with closing(sqlite3.connect(tmp_path / "models.db")) as db, db:
        db.execute("DELETE FROM model_calls WHERE id=?", (call,))
    with pytest.raises(KeyError, match=call):
        create().render(snapshot, after_seq=-1)

def test_tool_resolver_and_result_are_current(history):
    log, _, append, create = history
    append(0)
    log.save_binding("tool", {"target": "fixture"})
    outputs = log.writer("s", author="assistant", source="chat", body_types=(Output,),
                         content={}, check_call=lambda call: None)
    outputs.append("call", Output((ToolCall("tool", {"items": [1, "二"]}),), "continue"))
    ref = CallRef("call", 0)
    results = log.writer("s", author="tool", source="chat", body_types=(ToolResult,),
                         call_ref=ref, content={"text": check_text})
    results.append("result", ToolResult(ref, "success", (ContentPart("text", "done"),)))
    snapshot = log.reader("s").committed_snapshot()
    for name in ("first", "second"):
        projection = create(tool_name=lambda binding: name, tool_names=frozenset({"first", "second"}))
        request = projection.render(snapshot, after_seq=-1)
        function = request.messages[-2]["tool_calls"][0]["function"]
        assert function == {"name": name, "arguments": '{"items":[1,"二"]}'}
        assert request.messages[-1]["content"][0]["text"] == "done"


def test_inline_replay_keeps_captions_in_order_without_rendering_pixels(history):
    log, _, append, create = history
    append(0)
    messages = list(log.reader("s").committed_snapshot())
    image = ContentPart("artifact_ref", "image")
    messages[1] = replace(messages[1], body=Output((*messages[1].body.parts, image, image), "complete"),
                          metadata={"inline_media": {"display_artifacts": [
                              {"artifact_id": "image", "alt": "原图"},
                              {"artifact_id": "image", "alt": "同图对照"},
                          ]}})

    def render(part):
        assert part.kind != "artifact_ref"
        return render_content(part, artifacts={})

    request = create(renderer=render).render(tuple(messages), after_seq=-1)
    assert "原图、同图对照" in str(request.messages)


def test_usage_calibration_rejects_oversized_ratio_and_recovers(history):
    log, _, append, create = history
    reader = log.reader("s")

    # 1. Normal ratio (2x <= _MAX_USAGE_RATIO=4) calibrates upward.
    append(0, text="a" * 300, estimated_input_tokens=100,
           usage=contract.ModelUsage(input_tokens=200, output_tokens=10, coverage="exact"))
    projection = create()
    request = projection.render(reader.committed_snapshot(), after_seq=-1)
    raw = contract.estimate_tokens(request.messages, request.tools, chars_per_token=3)
    assert projection.estimate(request) == raw * 2

    # 2. Disproportionate usage (e.g. 5x > 4, stale stateful runner history) resets calibration.
    append(1, text="b" * 300, estimated_input_tokens=100,
           usage=contract.ModelUsage(input_tokens=500, output_tokens=10, coverage="exact"))
    projection = create()
    request = projection.render(reader.committed_snapshot(), after_seq=-1)
    raw = contract.estimate_tokens(request.messages, request.tools, chars_per_token=3)
    assert projection.estimate(request) == raw

    # 3. Subsequent normal usage (3x <= 4) re-enables calibration, capped at 3/4 window.
    append(2, text="c" * 300, estimated_input_tokens=100,
           usage=contract.ModelUsage(input_tokens=300, output_tokens=10, coverage="exact"))
    projection = create()
    request = projection.render(reader.committed_snapshot(), after_seq=-1)
    raw = contract.estimate_tokens(request.messages, request.tools, chars_per_token=3)
    assert projection.estimate(request) == min(raw * 3, 10000 - 10000 // 4)

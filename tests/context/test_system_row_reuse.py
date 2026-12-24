"""Prompt attribution stays local even when model rows share the same bytes."""
import pytest

from plugins.context.plugin import ContextBuilder
from plugins.models.contract import message_size
from plugins.openai_compatible.driver import _compile_chat_row
from tests.models.test_projection_turns import history as history


def test_system_row_reused_without_reusing_material_sources(history):
    log, _, append, create = history
    append(0)
    snapshot = log.reader("s").committed_snapshot()
    builder = ContextBuilder()

    def build(prompt, name):
        return builder.build(snapshot, model=create(), max_output_tokens=1, materials={
            "system_prompt": prompt, "prompt_sections": ((name, prompt),),
        })

    first = build("规则", "first")
    row = first.messages[0]
    size, wire = message_size(row), _compile_chat_row(row, False)
    with pytest.raises(TypeError):
        row["content"] = "edit"
    assert build("", "empty").messages[0]["role"] == "user"
    changed = build("changed", "second")
    assert changed.messages[0]["content"] == "changed"
    assert _compile_chat_row(changed.messages[0], False) != wire
    again = build("规则", "third")
    assert again.messages[0] is row
    assert message_size(again.messages[0]) is size
    assert _compile_chat_row(again.messages[0], False) is wire
    assert first.sources[0].label == "first"
    assert again.sources[0].label == "third"


def test_prompt_subclass_does_not_need_a_cache_key(history):
    class Prompt(str):
        __hash__ = None

    log, _, append, create = history
    append(0)
    request = ContextBuilder().build(
        log.reader("s").committed_snapshot(), model=create(), max_output_tokens=1,
        materials={"system_prompt": Prompt("private")},
    )
    assert request.messages[0]["content"] == "private"

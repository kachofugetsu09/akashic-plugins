"""Promotion requires verified user provenance for this exact topic entry."""
from contextlib import closing
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest

from plugins.compaction import message_summary
from plugins.ledger.contract import ContentPart, Input, Message, Output
from plugins.markdown_memory.documents import MEMORY, MEMORY_HEADINGS, InvalidDraft, Op
from plugins.markdown_memory.plugin import (
    Config, _check_consolidation, _check_profile_response, _consolidate, prepare_profile_draft,
)
from plugins.markdown_memory.store import MarkdownProfileStore
from plugins.models.contract import LLMResponse

DOC = "topics/style.md"
FACT = "- 输出使用中文"
OTHER = "- 观察到的习惯"


def response(*ops: Op) -> LLMResponse:
    return LLMResponse(json.dumps({"ops": [op.to_json() for op in ops]}, ensure_ascii=False))


def promote(old: str, line: str = "") -> Op:
    return Op("promote", DOC, old=old, line=line or old, section=MEMORY_HEADINGS[2])


def test_unverified_topic_and_pending_legacy_promotion(tmp_path: Path) -> None:
    store = MarkdownProfileStore(tmp_path, tmp_path / "receipts.db")
    (tmp_path / DOC).write_text(f"{FACT}\n{OTHER}\n")
    workspace = store.workspace(None)
    with pytest.raises(InvalidDraft, match="用户"):
        _check_consolidation(response(promote(FACT)), workspace, (DOC,), Config())
    ref = "consolidation:old"
    store.write_ops(ref, {"version": 3, "scope": None, "ops": [promote(FACT).to_json()]})
    store.apply(ref)
    assert FACT not in store.read(MEMORY)
    assert FACT in store.read(DOC)
    assert store.is_applied(ref)


async def test_user_evidence_survives_restart_but_not_rewrites(tmp_path: Path) -> None:
    store = MarkdownProfileStore(tmp_path, tmp_path / "receipts.db")
    now = datetime.now(UTC)
    messages = (
        Message("u", "room", 0, now, "user", "conversation", Input((ContentPart("text", FACT),))),
        Message("a", "room", 1, now, "assistant", "conversation", Output((ContentPart("text", OTHER),), "complete")),
        Message("w", "room", 2, now, "watch", "conversation", Input((ContentPart("text", "后台"),))),
    )
    config = Config(consolidate_min_drafts=1)
    models = MagicMock()
    provider = MagicMock()
    provider.descriptor.capabilities.context_window = 100_000
    provider.descriptor.capabilities.max_output_tokens = 4096
    provider.estimate_context_tokens.return_value = 1000
    models.independent_execution.return_value.__aenter__.return_value.use = AsyncMock(return_value=provider)
    provider.complete = AsyncMock(return_value=response(
        Op("create", DOC, line=FACT, description="style", message_ids=("u",)),
        Op("add", DOC, line=OTHER, message_ids=("a",)),
        Op("add", DOC, line="- 后台", message_ids=("w",)),
    ))
    draft = await prepare_profile_draft((messages,), store.workspace(None), models,
                                        compaction=message_summary, config=config)
    store.write_draft("summary", draft, session_key="room", generation=1)
    store.close()
    store = MarkdownProfileStore(tmp_path, tmp_path / "receipts.db")
    store.apply("summary")
    workspace = store.workspace(None)
    workspace.user_evidence = store.user_evidence(workspace.texts)
    assert workspace.user_evidence == {(DOC, FACT): "u"}

    rewritten = "- 用户偏好英文"
    for ops in (
        (promote(OTHER),),
        (promote("- 后台"),),
        (promote(FACT, rewritten),),
        (Op("prune", DOC, old=FACT, line=rewritten), promote(rewritten)),
        (Op("merge", DOC, olds=(FACT, OTHER), line=rewritten), promote(rewritten)),
        (promote(FACT), Op("prune", MEMORY, old=FACT, line=rewritten)),
    ):
        with pytest.raises(InvalidDraft, match="用户"):
            _check_consolidation(response(*ops), workspace, (DOC, MEMORY), config)
    with pytest.raises(InvalidDraft, match="配额"):
        _check_consolidation(response(promote(FACT)), workspace, (DOC,), Config(memory_budget=1))

    # A genuine Input may still update MEMORY directly. A background Input cannot.
    def direct(key: str) -> LLMResponse:
        return response(Op("add", MEMORY, line=FACT, section=MEMORY_HEADINGS[2], message_ids=(key,)))

    assert _check_profile_response(direct("u"), messages, workspace, config=config)
    with pytest.raises(InvalidDraft, match="用户"):
        _check_profile_response(direct("w"), messages, workspace, config=config)

    provider.complete.return_value = response(promote(FACT))
    await _consolidate(store, models, tmp_path / "profile.lock", config)
    assert store.read(MEMORY).count(FACT) == 1
    assert OTHER in store.read(DOC) and FACT not in store.read(DOC)
    assert not store.user_evidence(store.workspace(None).texts)
    assert not store.pending_source_refs()


@pytest.mark.parametrize("rewrite", [False, True])
def test_interrupted_apply_keeps_original_evidence_until_commit(tmp_path: Path, rewrite: bool) -> None:
    store = MarkdownProfileStore(tmp_path, tmp_path / "receipts.db")
    add = Op("create", DOC, description="style", line=FACT, message_ids=("u",))
    other = Op("add", DOC, line=OTHER, message_ids=("a",))
    store.write_draft("summary", {"ops": [add.to_json(), other.to_json()], "user_message_ids": ["u"]},
                      session_key="room", generation=1)
    store.apply("summary")
    changed = "- 改写后的条目"
    op = Op("prune", DOC, old=FACT, line=changed) if rewrite else promote(FACT)
    ref = "consolidation:pending"
    store.write_ops(ref, {"ops": [op.to_json()]})
    with closing(sqlite3.connect(store.receipts_path)) as conn:
        conn.execute("""CREATE TRIGGER interrupt BEFORE INSERT ON consolidation_writes
                        WHEN NEW.kind = 'markdown_ops_applied_v1'
                        BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
            store.apply(ref)
        assert not store.is_applied(ref)
        conn.execute("DROP TRIGGER interrupt")
    store = MarkdownProfileStore(tmp_path, store.receipts_path)
    store.apply(ref)
    assert store.is_applied(ref)
    assert not store.user_evidence(store.workspace(None).texts)
    if rewrite:
        assert changed in store.read(DOC)
        assert changed in store.entry_dates([DOC])[DOC]
        store.write_ops("consolidation:next", {"ops": [promote(changed).to_json()]})
        store.apply("consolidation:next")
        assert changed not in store.read(MEMORY)
    else:
        assert store.read(MEMORY).count(FACT) == 1
        assert FACT not in store.read(DOC)

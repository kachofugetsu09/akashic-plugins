"""Exercise frozen profile prompts and durable per-input topic reminders."""
from datetime import UTC, datetime
from pathlib import Path
import shutil

from agent.plugin_composition.config_input import save_config
from plugins.content.plugin import check_text
from plugins.context.contract import MATERIALS_V4, SummaryCoverage
from plugins.ledger.contract import ContentPart, Input, Message, Output
from plugins.ledger.log import SessionAttributes
from plugins.markdown_memory.plugin import _committed_input_ids
from plugins.markdown_memory.store import MarkdownProfileStore
from tests.test_default_reply import application


def install(sources: Path) -> None:
    shutil.copytree(Path(__file__).parents[2] / "plugins/markdown_memory", sources / "markdown_memory",
                    ignore=shutil.ignore_patterns("__pycache__"))
    data = sources.parent / "workspace/plugin-data"
    save_config(data / "context-builtin", {"prompt_sources": {"markdown_memory": "markdown_memory"},
                                           "summary_source": ["compaction", "compaction"]})
    save_config(data / "markdown_memory-builtin", {"surface_min_score": 0.01})


async def test_topic_changes_and_empty_receipts(tmp_path: Path) -> None:
    """New input sees manual changes, while an empty receipt survives restart."""
    root = tmp_path / "workspace/memory"
    async with application(tmp_path, replying=False, compaction=True, extra_sources=install) as (log, host):
        log.ensure_session("room", SessionAttributes())
        user = log.writer("room", author="user", source="conversation", body_types=(Input,), content={"text": check_text})
        assistant = log.writer("room", author="assistant", source="conversation", body_types=(Output,),
                               content={"text": check_text})
        async with host.live_root.context.open_service(MATERIALS_V4) as service, service.bind() as view:
            async def ask(key: str):
                user.append(key, Input((ContentPart("text", "orchid"),)))
                return await view.prepare(log.reader("room").snapshot(), "conversation")

            first = await ask("u1")
            (root / "topics/garden.md").write_text("- orchid care\n")
            assistant.append("a1", Output((ContentPart("text", "ok"),), "complete"))
            second = await ask("u2")
            assert first["system_prompt"] == second["system_prompt"]
            assert "orchid care" in str(second["reminders"])
            assistant.append("a2", Output((ContentPart("text", "ok"),), "complete"))
            third = await ask("u3")
            assert "orchid care" not in str(third["reminders"])

    store = MarkdownProfileStore(root, root / "markdown-profile-writes.db")
    try:
        assert store.read_surfaced("u1") == ""
        assert store.read_surfaced_docs({"u2"}) == {"topics/garden.md"}
        assert store.read_surfaced("u3") == ""
    finally:
        store.close()


def test_coverage_holes_keep_only_uncovered_outputs() -> None:
    """A covered input may still own an uncovered output in the same generation."""
    messages = tuple(
        Message(f"m{seq}", "room", seq, datetime.now(UTC), "user" if seq % 2 == 0 else "assistant",
                "conversation", Input((ContentPart("text", "q"),)) if seq % 2 == 0
                else Output((ContentPart("text", "a"),), "complete"), {})
        for seq in range(5)
    )
    coverage = SummaryCoverage(through_seq=3, anchor="m3", count=3, holes=(1,))
    assert _committed_input_ids(messages, coverage, "m4") == {"m0"}

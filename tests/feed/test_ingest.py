"""Exercise script polling against a real, isolated Feed database."""
import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys

from plugins.feed.content_source import _prepare_content_items
from plugins.feed.feed_runtime import backend, scripts
from plugins.feed.feed_runtime.events import parse_output


def _source(root: Path, now: datetime) -> scripts.ScriptSource:
    scripts.save_script(data_root=root, name="sample", url="https://example.org", code="unused",
                        note="", interval_seconds=300, report="ok")
    return scripts.due_script_sources(data_root=root, now=now)[0]


def test_surrogates_in_script_and_shared_ingest(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    source = _source(tmp_path, now)
    event = {"id": "key\ud83d", "title": "标题\ud83d", "content": "😀\udc00",
             "url": "https://example.org/\ud800", "author": "x\udfff"}
    outcome = parse_output(json.dumps({"status": "ok", "events": [
        event, {"id": "two", "url": "https://example.org/2", "title": "正常😀"},
    ], "note": "hello\ud800"}))
    assert outcome.succeeded
    assert outcome.events[0].title == "标题�"
    assert outcome.events[0].content == "😀�"
    scripts.describe(outcome).encode()
    scripts.record_outcome(data_root=tmp_path, source=source, outcome=outcome, now=now)
    with closing(backend._connect(backend.load_config(tmp_path))) as conn:
        row = conn.execute("SELECT * FROM sources").fetchone()
        saved = conn.execute("SELECT title, content, url, author FROM items ORDER BY rowid").fetchall()
        assert tuple(saved[0]) == ("标题�", "😀�", "https://example.org/�", "x�")
        assert saved[1]["title"] == "正常😀"
        # RSS and script input must agree on identity and hash, even without parse_output.
        event["entry_id"] = event.pop("id")
        event["published_at"] = "bad\ud800"
        counts = backend._ingest_items(conn, row, [event], now)
        assert counts["updated"] == 1
        assert conn.execute("SELECT count(*) FROM items").fetchone()[0] == 2
    assert "ok 2 条" in backend.feed_manage("list", data_root=tmp_path)
    bad = parse_output(r'{"status":"error","note":"oops\ud800"}')
    scripts.record_outcome(data_root=tmp_path, source=source, outcome=bad, now=now)
    assert "oops�" in backend.feed_manage("list", data_root=tmp_path)


def test_failed_batch_rolls_back_and_recovers(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    later = now + timedelta(minutes=5)
    source = _source(tmp_path, now)
    good = {"id": "1", "url": "https://example.org/1", "title": "before"}
    ok = parse_output(json.dumps({"status": "ok", "events": [good]}))
    scripts.record_outcome(data_root=tmp_path, source=source, outcome=ok, now=now)
    assert backend.retire_content_backlog(data_root=tmp_path, now=now) == 1
    batch = parse_output(json.dumps({"status": "ok", "events": [
        {**good, "title": "after"}, {**good, "id": "2", "title": "reject"},
    ]}))
    with closing(backend._connect(backend.load_config(tmp_path))) as conn:
        conn.execute("""CREATE TRIGGER reject_item BEFORE INSERT ON items WHEN NEW.title='reject'
                        BEGIN SELECT RAISE(ABORT, 'fixture failure'); END""")
        scripts.record_outcome(data_root=tmp_path, source=source, outcome=batch, now=later)
        state = conn.execute("SELECT * FROM poll_state").fetchone()
        assert state["last_status"] == "error" and state["last_count"] == 0
        assert state["last_polled_at"] == later.isoformat()
        assert state["last_success_at"] == now.isoformat()
        assert "fixture failure" in state["last_error"]
        assert "error 0 条" in backend.feed_manage("list", data_root=tmp_path)
        assert conn.execute("SELECT title FROM items").fetchone()[0] == "before"
        assert conn.execute("SELECT count(*) FROM acked_items").fetchone()[0] == 1
        assert not scripts.due_script_sources(data_root=tmp_path, now=later)
        conn.execute("DROP TRIGGER reject_item")
        retry = later + timedelta(minutes=5)
        assert scripts.due_script_sources(data_root=tmp_path, now=retry) == [source]
        scripts.record_outcome(data_root=tmp_path, source=source, outcome=batch, now=retry)
        state = conn.execute("SELECT * FROM poll_state").fetchone()
        assert state["last_error"] is None and state["last_success_at"] == retry.isoformat()
        assert conn.execute("SELECT count(*) FROM acked_items").fetchone()[0] == 0
        assert "ok 2 条" in backend.feed_manage("list", data_root=tmp_path)
        # A delayed result from the previous version must not change health.
        assert _source(tmp_path, retry).version == 2
        scripts.record_outcome(data_root=tmp_path, source=source, outcome=ok, now=retry)
        assert conn.execute("SELECT last_polled_at FROM poll_state").fetchone()[0] is None


def test_prepare_content_items_subprocess_isolated(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    source = _source(tmp_path, now)
    outcome = parse_output(json.dumps({
        "status": "ok",
        "events": [{
            "id": "iso-1",
            "url": "https://example.org/iso-1",
            "title": "isolated mode",
            "published_at": now.isoformat(),
        }],
    }))
    scripts.record_outcome(data_root=tmp_path, source=source, outcome=outcome, now=now)

    # 模拟 FeedContentRuntime._prepare_content_items：以 -I 孤立模式按文件路径直接执行 backend.py。
    proc = subprocess.run(
        [sys.executable, "-I", str(Path(backend.__file__)), "prepare-content-items", str(tmp_path), now.isoformat()],
        check=True,
        capture_output=True,
        text=True,
    )
    cli_items = json.loads(proc.stdout)
    assert len(cli_items) == 1
    assert cli_items[0]["payload"]["title"] == "isolated mode"

    prepared = asyncio.run(_prepare_content_items(tmp_path, now))
    assert len(prepared) == 1
    assert prepared[0]["item_id"] == cli_items[0]["item_id"]

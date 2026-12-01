from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import aiohttp
from aiohttp import web
import pytest
from telegram.error import BadRequest, RetryAfter

from agent.plugin_composition.tasks import Task
from plugins.channels.contract import (
    DURABLE_PROVIDER_MESSAGE_ID,
    AttachmentKind,
    AttachmentRef,
)
from plugins.ledger.contract import ContentPart, Input, Message, Output
from plugins.reply.status import ReplyState
from plugins.telegram_channel.config import TelegramChannelConfig
from plugins.telegram_channel.media_group import MediaGroupCollector
from plugins.telegram_channel.stream_bridge import TelegramReplyStreamBridge
from plugins.telegram_channel.telegram_utils import (
    STREAM_PENDING_SUFFIX,
    STREAM_TOOL_HINT_SUFFIX,
    TelegramBotRateCoordinator,
    TelegramStreamPacer,
    format_stream_preview,
    format_telegram_target,
    is_edit_unrecoverable,
    is_message_not_modified,
    normalize_stream_text,
    parse_telegram_target,
)
from plugins.telegram_sender.sender import TelegramSender


def test_target_topic_parsing_and_formatting() -> None:
    assert parse_telegram_target("4242") == (4242, None)
    assert parse_telegram_target("-100987654/42") == (-100987654, 42)
    assert format_telegram_target(4242, None) == "4242"
    assert format_telegram_target(-100987654, 42) == "-100987654/42"
    with pytest.raises(ValueError):
        _ = parse_telegram_target("0")
    with pytest.raises(ValueError):
        _ = parse_telegram_target("-1001/0")


def test_config_validates_api_base_and_token() -> None:
    cfg = TelegramChannelConfig.model_validate(
        {
            "enabled": False,
            "api_base": "http://127.0.0.1:18790",
            "stream_enabled": True,
            "media_group_window_ms": 700,
        }
    )
    assert cfg.api_base == "http://127.0.0.1:18790"
    with pytest.raises(ValueError):
        _ = TelegramChannelConfig.model_validate(
            {"enabled": False, "api_base": "ftp://example.com"}
        )


def test_stream_pacer_burst_bucket_and_virtual_429_shift() -> None:
    coord = TelegramBotRateCoordinator()
    pacer = TelegramStreamPacer(
        coord,
        draft_interval_s=0.3,
        group_edit_interval_s=5.0,
        typing_interval_s=4.0,
        bot_rate_per_s=1.0,
        bot_burst=3.0,
    )
    # 初始突发 3 个令牌：0.0s, 0.3s, 0.6s 连续三次放行
    assert pacer.try_acquire(1001, "draft", now=10.0) is True
    assert pacer.try_acquire(1001, "draft", now=10.1) is False  # < 300ms 门控丢帧
    assert pacer.try_acquire(1001, "draft", now=10.31) is True
    assert pacer.try_acquire(1001, "draft", now=10.62) is True
    # 突发耗尽：10.95s 虽然过了 300ms 门控，但令牌桶仅补充 ~0.95 个，需等到 ~11.0s
    assert pacer.try_acquire(1001, "draft", now=10.95) is False
    assert pacer.try_acquire(1001, "draft", now=11.05) is True

    # 命中 429 retry_after=6s：虚拟时间戳平移，不阻塞且与持久发送器共享冷却期
    delay = pacer.on_rate_limit(1001, "draft", 6.0, now=11.1)
    assert delay == 6.0
    assert coord.cooldown_until(1001) == pytest.approx(17.1)
    assert pacer.try_acquire(1001, "draft", now=15.0) is False
    assert pacer.try_acquire(1001, "draft", now=17.15) is True

    # 群聊 5000ms 门控（上限 12 次/分钟）
    assert pacer.try_acquire(-2002, "group_edit", now=20.0) is True
    assert pacer.try_acquire(-2002, "group_edit", now=23.5) is False
    assert pacer.try_acquire(-2002, "group_edit", now=25.05) is True


def test_stream_preview_windowing_and_error_classifiers() -> None:
    assert normalize_stream_text("hello\n……") == "hello"
    long_doc = "第一段完整句子。\n" * 600
    preview = format_stream_preview(long_doc, max_chars=400, suffix=STREAM_PENDING_SUFFIX)
    assert len(preview) <= 400
    assert preview.startswith("…\n")
    assert preview.endswith(STREAM_PENDING_SUFFIX)
    assert is_message_not_modified(BadRequest("Message is not modified"))
    assert is_edit_unrecoverable(BadRequest("Message to edit not found"))


@pytest.mark.asyncio
async def test_media_group_collector_aggregates_and_preserves_order() -> None:
    flushed: list[list[str]] = []

    async def on_flush(items: list[str]) -> None:
        flushed.append(items)

    collector = MediaGroupCollector[str](window_s=0.08, on_flush=on_flush)
    assert collector.push(42, "alb-1", "img1") is True
    assert collector.push(42, "alb-1", "img2") is True
    assert collector.push(42, "alb-1", "img3") is True
    await asyncio.sleep(0.14)
    assert flushed == [["img1", "img2", "img3"]]

    # 同会话紧跟普通消息时立即提前 flush，保证顺序
    assert collector.push(42, "alb-2", "doc1") is True
    assert collector.push(42, "alb-2", "doc2") is True
    await collector.flush_chat(42)
    assert flushed[-1] == ["doc1", "doc2"]
    await collector.close()


class _FakeBot:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_draft_429_once = False
        self._next_id = 10

    async def send_chat_action(self, **kwargs: Any) -> bool:
        self.calls.append(("sendChatAction", kwargs))
        return True

    async def send_message_draft(self, **kwargs: Any) -> bool:
        if self.fail_draft_429_once:
            self.fail_draft_429_once = False
            self.calls.append(("sendMessageDraft:429", kwargs))
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter('ignore')
                err = RetryAfter(0.25)
            raise err
        self.calls.append(("sendMessageDraft", kwargs))
        return True

    async def send_message(self, **kwargs: Any) -> Any:
        self._next_id += 1
        self.calls.append(("sendMessage", {**kwargs, "message_id": self._next_id}))

        @dataclass
        class _Sent:
            message_id: int

        return _Sent(self._next_id)

    async def edit_message_text(self, **kwargs: Any) -> bool:
        self.calls.append(("editMessageText", kwargs))
        return True

    async def delete_message(self, **kwargs: Any) -> bool:
        self.calls.append(("deleteMessage", kwargs))
        return True


class _FakeTask(Task):
    def __init__(self, handle: str = "task-1") -> None:
        self._handle = handle
        self._active = True
        self._callbacks: list[Any] = []

    @property
    def handle(self) -> str:
        return self._handle

    @property
    def active(self) -> bool:
        return self._active

    def on_close(self, callback: Any) -> None:
        self._callbacks.append(callback)


@pytest.mark.asyncio
async def test_stream_bridge_private_draft_tool_pause_and_group_edit() -> None:
    state = ReplyState()
    bot = _FakeBot()
    bot.fail_draft_429_once = True
    pacer = TelegramStreamPacer(
        draft_interval_s=0.05,
        group_edit_interval_s=0.12,
        typing_interval_s=0.15,
        bot_rate_per_s=20.0,
        bot_burst=3.0,
    )

    async def borrow() -> Any:
        return state.read

    bridge = TelegramReplyStreamBridge(
        borrow_reply_status=borrow,
        get_bot=lambda: bot,  # type: ignore[return-value]
        is_ready=lambda: True,
        pacer=pacer,
    )
    serve_task = asyncio.create_task(bridge.serve())
    await asyncio.sleep(0.03)

    # 1. 私聊会话：开局 typing -> 第 1 段流式(含一次 429 自动跳过) -> 工具等待提示 -> 第 2 段流式
    t1 = _FakeTask("h-priv")
    with state.open(t1, "telegram:4242", "conversation") as preview:
        await asyncio.sleep(0.05)  # 思考阶段触发 typing
        with preview("m-1") as delta:
            await delta({"content_delta": "先查一下日志"})
            await asyncio.sleep(0.06)  # 首帧 429 虚拟时间戳后移 0.25s
            await delta({"content_delta": "，冷却期间累积不阻塞"})
            await asyncio.sleep(0.26)  # 冷却期满
            await delta({"content_delta": "，请稍等"})
            await asyncio.sleep(0.08)  # 立即带出完整最新快照
        await asyncio.sleep(0.08)  # 工具调用期间触发工具提示草稿
        with preview("m-2") as delta2:
            await delta2({"content_delta": "查到了：一切正常。"})
            await asyncio.sleep(0.08)

    await asyncio.sleep(0.05)
    methods = [name for name, _ in bot.calls]
    assert "sendChatAction" in methods
    assert "sendMessageDraft:429" in methods
    draft_texts = [kw["text"] for name, kw in bot.calls if name == "sendMessageDraft"]
    assert any("先查一下日志，冷却期间累积不阻塞，请稍等" in txt for txt in draft_texts)
    assert any(STREAM_TOOL_HINT_SUFFIX.strip() in txt for txt in draft_texts)
    assert any("查到了：一切正常。" in txt for txt in draft_texts)

    # 2. 群聊话题会话：首帧占位 -> 低频编辑 -> 结束自动撤下临时气泡
    bot.calls.clear()
    t2 = _FakeTask("h-grp")
    with state.open(t2, "telegram:-100888/42", "conversation") as preview_g:
        with preview_g("mg-1") as deltag:
            await deltag({"content_delta": "群聊第一句"})
            await asyncio.sleep(0.04)
            await deltag({"content_delta": "，紧跟增量被门控合并"})
            await asyncio.sleep(0.15)
            await deltag({"content_delta": "，第二帧编辑生效"})
            await asyncio.sleep(0.05)

    await asyncio.sleep(0.06)
    await bridge.stop()
    serve_task.cancel()
    _ = await asyncio.gather(serve_task, return_exceptions=True)

    g_methods = [name for name, _ in bot.calls]
    assert "sendMessage" in g_methods
    assert "editMessageText" in g_methods
    assert "deleteMessage" in g_methods
    first_send = next(kw for name, kw in bot.calls if name == "sendMessage")
    assert first_send["message_thread_id"] == 42


@dataclass
class _StubReader:
    latest: Message | None

    def attachments(self, _mid: str) -> tuple[AttachmentRef, ...]:
        return ()

    def latest_input(self, _source: str, *, through_seq: int) -> Message | None:
        del through_seq
        return self.latest


@dataclass
class _StubCatalog:
    latest: Message | None

    def reader(self, _sid: str) -> _StubReader:
        return _StubReader(self.latest)


class _StubArtifacts:
    async def acquire(self, _ref: AttachmentRef) -> Any:
        raise AssertionError("unreachable")


@pytest.mark.asyncio
async def test_telegram_sender_topic_reply_and_429_recovery() -> None:
    received: list[dict[str, Any]] = []
    attempts = 0

    async def handle_send(request: web.Request) -> web.Response:
        nonlocal attempts
        attempts += 1
        payload = await request.json()
        received.append(payload)
        if attempts == 1:
            return web.json_response(
                {
                    "ok": False,
                    "error_code": 429,
                    "description": "Too Many Requests: retry after 0.1",
                    "parameters": {"retry_after": 0.1},
                },
                status=429,
            )
        return web.json_response({"ok": True, "result": {"message_id": 777}})

    app = web.Application()
    app.router.add_post("/bot123:tok/sendMessage", handle_send)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    now = datetime.now(timezone.utc)
    in_msg = Message(
        session_id="telegram:-100888/42",
        message_id="in-1",
        seq=1,
        source="conversation",
        author="user",
        recorded_at=now,
        body=Input(
            parts=(
                ContentPart(
                    kind="channel.origin",
                    value={
                        "channel": "telegram",
                        "chat_id": "-100888/42",
                        DURABLE_PROVIDER_MESSAGE_ID: "55",
                    },
                ),
                ContentPart(kind="text", value="请问进度？"),
            )
        ),
    )
    out_msg = Message(
        session_id="telegram:-100888/42",
        message_id="out-1",
        seq=2,
        source="conversation",
        author="assistant",
        recorded_at=now,
        body=Output(
            finish="complete",
            parts=(ContentPart(kind="text", value="**已完成**部署验证。"),),
        ),
    )

    try:
        async with aiohttp.ClientSession() as client:
            sender = TelegramSender(
                client,
                f"http://127.0.0.1:{port}",
                "123:tok",
                _StubCatalog(in_msg),  # type: ignore[arg-type]
                _StubArtifacts(),  # type: ignore[arg-type]
            )
            res = await sender.send("k1", "-100888/42", out_msg)
        assert res.status == "delivered"
        assert res.provider_ids == ("777",)
        assert attempts == 2
        sent_payload = received[-1]
        assert sent_payload["chat_id"] == -100888
        assert sent_payload["message_thread_id"] == 42
        assert sent_payload["reply_parameters"] == {
            "message_id": 55,
            "allow_sending_without_reply": True,
        }
    finally:
        await runner.cleanup()


def test_tool_trace_unwraps_bridged_calls_and_folds_beyond_three() -> None:
    from plugins.ledger.contract import CallRef
    from plugins.telegram_channel.tool_trace import (
        ToolStepView,
        TurnTraceSnapshot,
        format_tool_trace_block,
        summarize_tool_input,
    )

    name, summary = summarize_tool_input(
        "tool_call",
        {"name": "web_search", "arguments": {"query": "BDIC3024J 期末重点"}},
    )
    assert name == "web_search"
    assert "BDIC3024J" in summary

    sh_name, sh_sum = summarize_tool_input(
        "shell",
        {"description": "跑单测", "command": "pytest -q tests/telegram_channel\necho ok"},
    )
    assert sh_name == "shell"
    assert "$ pytest -q" in sh_sum

    steps = (
        ToolStepView(CallRef("m1", 0), "load_tools", "calendar@github", "completed"),
        ToolStepView(CallRef("m2", 0), "calendar_list", "2026-12-02", "completed"),
        ToolStepView(CallRef("m3", 0), "read_file", "memory/topics/user.md (0..80)", "completed", "80 行"),
        ToolStepView(CallRef("m4", 0), "shell", "$ rg BDIC3024J", "completed", "exit=0"),
        ToolStepView(CallRef("m5", 0), "web_search", '"BDIC3024J"', "running"),
    )
    snap = TurnTraceSnapshot(("收到，我先去核对一下你的日程和笔记。",), steps)
    running_block = format_tool_trace_block(snap, answering=False)
    assert "· 前 1 步工具已完成" in running_block
    assert "load_tools" not in running_block
    assert "✓ read_file · memory/topics/user.md (0..80) (80 行)" in running_block
    assert '▸ web_search · "BDIC3024J"' in running_block

    done_steps = tuple(
        ToolStepView(s.call_key, s.name, s.summary, "completed", s.result_note)
        for s in steps
    )
    folded_header = format_tool_trace_block(
        TurnTraceSnapshot(snap.preamble_texts, done_steps),
        answering=True,
    )
    assert folded_header == "[已调用 4 步工具：calendar_list、read_file、shell 等]"


def test_topic_explicit_reply_filters_root_thread_id_and_slash_target() -> None:
    from types import SimpleNamespace
    from plugins.telegram_channel.channel import (
        _extract_explicit_reply,
        _has_exact_username_mention,
        _parse_slash_command,
    )

    fake_root_reply = SimpleNamespace(message_id=42, text="Topic Root")
    topic_msg_not_reply = SimpleNamespace(
        is_topic_message=True,
        message_thread_id=42,
        reply_to_message=fake_root_reply,
    )
    assert _extract_explicit_reply(topic_msg_not_reply) is None

    real_reply = SimpleNamespace(message_id=99, text="具体某句话")
    topic_msg_real_reply = SimpleNamespace(
        is_topic_message=True,
        message_thread_id=42,
        reply_to_message=real_reply,
    )
    assert _extract_explicit_reply(topic_msg_real_reply) is real_reply

    assert _parse_slash_command("/stop@OtherBot") == ("/stop", "otherbot")
    assert _has_exact_username_mention("你好 @Akashic_Bot 帮我看看", "akashic_bot") is True
    assert _has_exact_username_mention("邮箱 foo@akashic_bot_extra", "akashic_bot") is False



def test_utf16_plain_chunking_handles_dense_surrogate_pairs() -> None:
    from plugins.telegram_channel.telegram_utils import split_utf16_chunks, utf16_units
    from plugins.telegram_sender.sender import _split_utf16_plain

    # 3000 个补充平面字符 = 6000 UTF-16 code units (> 4090)，按字符切片会越界，按 UTF-16 必须切成 2 段
    dense = "\U0001d400" * 3000
    assert len(dense) == 3000
    assert utf16_units(dense) == 6000
    ch1 = split_utf16_chunks(dense, 4090)
    ch2 = _split_utf16_plain(dense, 4090)
    assert len(ch1) == 2 and len(ch2) == 2
    assert all(utf16_units(piece) <= 4090 for piece in ch1)
    assert all(utf16_units(piece) <= 4090 for piece in ch2)
    assert "".join(ch1) == dense


def test_long_turn_paging_and_terminal_fence() -> None:
    from types import SimpleNamespace
    from plugins.ledger.contract import CallRef, ContentPart, Input, Output, ToolCall, ToolResult
    from plugins.telegram_channel.tool_trace import (
        has_terminal_event_since,
        read_current_turn_trace,
    )

    msgs: list[object] = []

    def add(mid: str, body: object) -> None:
        msgs.append(SimpleNamespace(seq=len(msgs), message_id=mid, body=body))

    add("u-start", Input((ContentPart("text", "跑 80 步长任务"),)))
    # 写入 75 步工具调用（共 150 条消息，远超单页 64 条）
    for i in range(75):
        mid = f"m-{i}"
        add(
            mid,
            Output(
                (
                    ToolCall("p:shell", {"command": f"echo {i}"}),
                    ContentPart("model.facts", {"wire_tool_calls": {"0": {"name": "shell", "arguments": {"command": f"echo {i}"}}}}),
                ),
                "continue",
            ),
        )
        add(f"r-{i}", ToolResult(CallRef(mid, 0), "success", (ContentPart("text", '{"exit_code": 0}'),)))

    class _Reader:
        def head(self) -> int:
            return len(msgs) - 1
        def read(self, *, after_seq: int = -1, limit: int = 64):
            return tuple(m for m in msgs if getattr(m, "seq") > after_seq)[:limit]

    class _Catalog:
        def reader(self, _sid: str):
            return _Reader()

    cat = _Catalog()
    snap = read_current_turn_trace(cat, "telegram:1")  # type: ignore[arg-type]
    assert len(snap.steps) == 75
    assert snap.turn_settled is False
    assert has_terminal_event_since(cat, "telegram:1", 0) is False  # type: ignore[arg-type]

    # 一旦写入 finish="complete"，终态栅栏立即触发阻止后续幽灵草稿
    add("final-1", Output((ContentPart("text", "全部完成"),), "complete"))
    assert has_terminal_event_since(cat, "telegram:1", 0) is True  # type: ignore[arg-type]
    snap_after = read_current_turn_trace(cat, "telegram:1")  # type: ignore[arg-type]
    assert snap_after.turn_settled is True


@pytest.mark.asyncio
async def test_sender_rejects_missing_or_corrupted_artifact_cleanly() -> None:
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from plugins.channels.contract import AttachmentRef
    from plugins.ledger.contract import ContentPart, Message, Output
    from plugins.telegram_sender.sender import AttachmentReadError, read_content

    good_bytes = b"hello-world"
    bad_ref = AttachmentRef(
        artifact_id="art-1",
        kind=AttachmentKind.FILE,
        filename="a.txt",
        media_type="text/plain",
        size_bytes=len(good_bytes),
        sha256="0" * 64,
    )

    class _Cat:
        def reader(self, _sid: str):
            return SimpleNamespace(attachments=lambda _mid: (bad_ref,))

    class _Lease:
        ref = bad_ref
        async def read_bytes(self, *, max_bytes: int) -> bytes:
            return good_bytes[:max_bytes]
        async def aclose(self) -> None:
            return None

    class _Art:
        async def acquire(self, _ref: AttachmentRef):
            return _Lease()

    # 1. Missing artifact_id -> AttachmentReadError (not KeyError)
    msg_missing = Message(
        session_id="telegram:1",
        message_id="m1",
        seq=1,
        source="conversation",
        author="assistant",
        recorded_at=datetime.now(timezone.utc),
        body=Output(parts=(ContentPart("artifact_ref", "nonexistent"),), finish="complete"),
    )
    with pytest.raises(AttachmentReadError):
        await read_content(msg_missing, _Cat(), _Art())  # type: ignore[arg-type]

    # 2. Corrupted sha256 -> AttachmentReadError
    msg_bad_sha = Message(
        session_id="telegram:1",
        message_id="m2",
        seq=2,
        source="conversation",
        author="assistant",
        recorded_at=datetime.now(timezone.utc),
        body=Output(parts=(ContentPart("artifact_ref", "art-1"),), finish="complete"),
    )
    with pytest.raises(AttachmentReadError):
        await read_content(msg_bad_sha, _Cat(), _Art())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_album_timer_expiry_during_slow_flush_preserves_fifo_with_single() -> None:
    """复现并守护第二轮审查竞态 #1：前序批次占锁期间定时器到期，紧随的普通消息绝不能插队到该相册之前。"""
    batches: list[list[str]] = []
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def on_flush(items: list[str]) -> None:
        if items == ["g1"]:
            first_entered.set()
            await release_first.wait()
        batches.append(list(items))

    collector = MediaGroupCollector[str](window_s=0.03, on_flush=on_flush)
    # 1. 先让 g1 占住该 chat 的串行排空锁
    assert collector.push(777, "alb-1", "g1") is True
    await asyncio.wait_for(first_entered.wait(), timeout=1.0)

    # 2. 在锁被占用期间推入第二个相册 alb-2，并等待其定时器到期（触发 _schedule_flush）
    assert collector.push(777, "alb-2", "g2-1") is True
    assert collector.push(777, "alb-2", "g2-2") is True
    await asyncio.sleep(0.05)  # alb-2 已从 _groups 移入 _ready 队列，但因锁被 g1 持有尚未执行

    # 3. 此时紧跟一条普通消息进入 submit_single_in_order
    single_task = asyncio.create_task(collector.submit_single_in_order(777, "ordinary-after"))
    await asyncio.sleep(0.01)

    # 4. 释放 g1，验证最终顺序严格为 g1 -> alb-2 -> ordinary-after
    release_first.set()
    await asyncio.wait_for(single_task, timeout=1.0)
    await collector.close()

    assert batches == [["g1"], ["g2-1", "g2-2"], ["ordinary-after"]]


@pytest.mark.asyncio
async def test_inflight_slow_draft_drains_strictly_before_sender_final_send() -> None:
    """复现并守护第二轮审查竞态 #2：慢速在途 sendMessageDraft 必须先于 TelegramSender 正式 sendMessage 完成，且其后零幽灵草稿。"""
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from plugins.ledger.contract import ContentPart, Input, Message, Output
    from plugins.telegram_sender.sender import TelegramSender

    events: list[str] = []
    draft_in_flight = asyncio.Event()
    allow_draft_finish = asyncio.Event()

    class _SlowDraftBot(_FakeBot):
        async def send_message_draft(self, **kwargs: Any) -> bool:
            events.append("draft:start")
            draft_in_flight.set()
            await allow_draft_finish.wait()
            events.append("draft:end")
            self.calls.append(("sendMessageDraft", kwargs))
            return True

    msgs: list[Any] = [
        SimpleNamespace(seq=0, message_id="u1", body=Input((ContentPart("text", "hi"),))),
    ]

    class _Reader:
        def head(self) -> int:
            return len(msgs) - 1
        def read(self, *, after_seq: int = -1, limit: int = 64):
            return tuple(m for m in msgs if m.seq > after_seq)[:limit]
        def attachments(self, _mid: str):
            return ()
        def latest_input(self, _src: str, *, through_seq: int):
            del through_seq
            return None

    class _Catalog:
        def reader(self, _sid: str):
            return _Reader()

    class _FakeHttpResp:
        status = 200
        headers: dict[str, str] = {}
        async def read(self) -> bytes:
            return b'{"ok": true, "result": {"message_id": 88}}'
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args: object) -> None:
            return None

    class _FakeHttpSession:
        def post(self, url: str, **kwargs: Any):
            del url, kwargs
            events.append("final:sendMessage")
            return _FakeHttpResp()

    state = ReplyState()
    bot = _SlowDraftBot()
    catalog = _Catalog()
    pacer = TelegramStreamPacer(
        draft_interval_s=0.02,
        bot_rate_per_s=50.0,
        bot_burst=5.0,
    )

    bridge = TelegramReplyStreamBridge(
        borrow_reply_status=lambda: asyncio.sleep(0, result=state.read),
        get_bot=lambda: bot,  # type: ignore[return-value]
        is_ready=lambda: True,
        pacer=pacer,
        catalog=catalog,  # type: ignore[arg-type]
    )
    serve_task = asyncio.create_task(bridge.serve())
    await asyncio.sleep(0.02)

    chat_id = 991001
    sid = f"telegram:{chat_id}"
    t = _FakeTask("h-race")
    with state.open(t, sid, "conversation") as preview:
        with preview("p1") as delta:
            await delta({"content_delta": "正在流式输出第一帧"})
            await asyncio.wait_for(draft_in_flight.wait(), timeout=1.0)
            # 草稿网络请求仍在途中时，账本落入终态且 TelegramSender 并发启动投递
            final_msg = Message(
                session_id=sid,
                message_id="out-final",
                seq=1,
                source="conversation",
                author="assistant",
                recorded_at=datetime.now(timezone.utc),
                body=Output(parts=(ContentPart("text", "正式终态消息"),), finish="complete"),
            )
            msgs.append(final_msg)
            sender = TelegramSender(
                _FakeHttpSession(),  # type: ignore[arg-type]
                "http://127.0.0.1:9",
                "tok-race",
                catalog,  # type: ignore[arg-type]
                SimpleNamespace(),  # type: ignore[arg-type]
            )
            send_task = asyncio.create_task(sender.send("k", str(chat_id), final_msg))
            await asyncio.sleep(0.03)
            # 此时在途 draft 尚未结束，final:sendMessage 必须仍在等待 per-chat 共享锁！
            assert "final:sendMessage" not in events
            allow_draft_finish.set()
            res = await asyncio.wait_for(send_task, timeout=1.0)
            assert res.status == "delivered"

    await asyncio.sleep(0.06)
    await bridge.stop()
    serve_task.cancel()
    try:
        await serve_task
    except asyncio.CancelledError:
        pass

    assert events == ["draft:start", "draft:end", "final:sendMessage"]

"""QQ 官方机器人（开放平台 WebSocket + OpenAPI）单元测试与本地模拟 E2E 验证。"""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from typing import Any

import aiohttp
from aiohttp import web
import pytest
import websockets

from agent.plugin_composition.credentials import CredentialRef
from plugins.channels.contract import (
    AttachmentKind,
    AttachmentRef,
    ChannelFactoryContext,
    ChannelPresentationPorts,
    ChannelRuntimePorts,
    ControlReceipt,
    ControlResponseBodies,
    DeliveryStatus,
    ProviderDeliveryRequest,
    RawInbound,
    StreamDeltaPresentation,
    TurnOutputCompletedPresentation,
    TurnStartedPresentation,
    TurnStreamCallback,
    TurnStreamEvent,
    TurnStreamEventKind,
)
from plugins.ledger.contract import ContentPart, Input, Message
from plugins.qq_channel.channel import QQChannelAdapter
from plugins.qq_channel.client import QQBotClient, parse_target
from plugins.qq_channel.face_tags import parse_face_tags, split_text, strip_inline_markup
from plugins.qq_sender.sender import QQSender


# ---- 1. 纯函数测试 ----


def test_qq_face_tags_and_targets() -> None:
    ext = base64.b64encode(json.dumps({"text": "微笑"}).encode("utf-8")).decode("ascii")
    raw = f'你好 <faceType=1,faceId="14",ext="{ext}"> 世界'
    assert parse_face_tags(raw) == "你好 【表情: 微笑】 世界"

    assert strip_inline_markup("## 标题\n看 **重点** [文档](https://a.test)") == "标题\n看 重点 文档 (https://a.test)"
    assert len(split_text("段1\n\n" + "x" * 2500, limit=2000)) == 2

    assert parse_target("c2c:OPENID_123").canonical == "c2c:OPENID_123"
    assert parse_target("group:GRP_456").canonical == "group:GRP_456"
    assert parse_target("channel:CH_789").canonical == "channel:CH_789"
    with pytest.raises(ValueError, match="user_openid"):
        parse_target("c2c:12345678-1234-1234-1234-1234567890ab")


# ---- 2. 本地模拟 QQ 开放平台 HTTP + WebSocket 网关 ----


class _FakeProviderClient:
    def __init__(self, secret: str) -> None:
        self._secret = secret
        self.closed = False

    def credential(self, ref: CredentialRef) -> str:
        return self._secret

    async def aclose(self) -> None:
        self.closed = True


@dataclass
class _FakeIngress:
    admitted: list[RawInbound] = field(default_factory=list)
    event: asyncio.Event = field(default_factory=asyncio.Event)

    async def admit(self, raw: RawInbound) -> bool:
        self.admitted.append(raw)
        self.event.set()
        return True


class _FakeIdentity:
    def resolve(self, value: str) -> str | None:
        return value


class _FakeControl:
    def __init__(self) -> None:
        self.interrupted: list[RawInbound] = []
        self.event = asyncio.Event()

    async def interrupt(
        self,
        raw: RawInbound,
        *,
        response_bodies: ControlResponseBodies,
    ) -> ControlReceipt:
        self.interrupted.append(raw)
        self.event.set()
        return ControlReceipt(accepted=True, reason="interrupted")


class _FakeStreamSub:
    def __init__(self) -> None:
        self.closed = False

    def close_admission(self) -> None:
        pass

    async def await_quiescence(self) -> None:
        pass

    async def close(self) -> None:
        self.closed = True


class _FakeTurnStreamPort:
    def __init__(self) -> None:
        self.callback: TurnStreamCallback | None = None
        self.sub = _FakeStreamSub()

    def subscribe(self, callback: TurnStreamCallback) -> _FakeStreamSub:
        self.callback = callback
        return self.sub


class _FakeLease:
    def __init__(self, ref: AttachmentRef, data: bytes) -> None:
        self.ref = ref
        self._data = data

    async def read_bytes(self, *, max_bytes: int) -> bytes:
        return self._data[:max_bytes]

    async def aclose(self) -> None:
        return None


class _FakeAttachmentStore:
    def __init__(self) -> None:
        self.items: dict[str, tuple[AttachmentRef, bytes]] = {}
        self._seq = 0

    async def import_bytes(
        self,
        data: bytes,
        *,
        kind: AttachmentKind,
        filename: str,
        media_type: str,
    ) -> AttachmentRef:
        self._seq += 1
        art_id = f"qq-art-{self._seq}"
        ref = AttachmentRef(
            artifact_id=art_id,
            kind=kind,
            filename=filename,
            media_type=media_type,
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )
        self.items[art_id] = (ref, data)
        return ref

    async def acquire(self, ref: AttachmentRef) -> _FakeLease:
        _, data = self.items[ref.artifact_id]
        return _FakeLease(ref, data)


@asynccontextmanager
async def _mock_qq_platform() -> Any:
    """启动本地模拟 QQ 开放平台 HTTP API + WebSocket 网关。"""
    state: dict[str, Any] = {
        "token_requests": 0,
        "c2c_messages": [],
        "group_messages": [],
        "channel_messages": [],
        "stream_shards": [],
        "uploads": [],
        "ws_ready": asyncio.Event(),
        "ws_outbound": asyncio.Queue(),
        "media_bytes": b"\x89PNG\r\n\x1a\nQQ-INBOUND-IMG",
    }

    async def ws_handler(ws: Any) -> None:
        await ws.send(json.dumps({"op": 10, "d": {"heartbeat_interval": 30000}}))
        identify_raw = await ws.recv()
        identify = json.loads(identify_raw)
        assert identify["op"] == 2
        await ws.send(json.dumps({"op": 0, "s": 1, "t": "READY", "d": {"session_id": "qq-sess-1"}}))
        state["ws_ready"].set()
        closed_task = asyncio.create_task(ws.wait_closed())
        try:
            while not closed_task.done():
                get_task = asyncio.create_task(state["ws_outbound"].get())
                done, _ = await asyncio.wait(
                    {get_task, closed_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if closed_task in done:
                    get_task.cancel()
                    break
                event = get_task.result()
                await ws.send(json.dumps(event))
        except (websockets.ConnectionClosed, asyncio.CancelledError):
            pass
        finally:
            closed_task.cancel()

    ws_server = await websockets.serve(ws_handler, "127.0.0.1", 0)
    ws_port = ws_server.sockets[0].getsockname()[1]
    ws_url = f"ws://127.0.0.1:{ws_port}"

    async def handle_token(request: web.Request) -> web.Response:
        state["token_requests"] += 1
        return web.json_response({"access_token": f"qq-tok-{state['token_requests']}", "expires_in": "7200"})

    async def handle_gateway(request: web.Request) -> web.Response:
        return web.json_response({"url": ws_url})

    async def handle_c2c_msg(request: web.Request) -> web.Response:
        body = await request.json()
        state["c2c_messages"].append((request.match_info["openid"], body))
        return web.json_response({"id": f"c2c-msg-{len(state['c2c_messages'])}"})

    async def handle_group_msg(request: web.Request) -> web.Response:
        body = await request.json()
        state["group_messages"].append((request.match_info["group_openid"], body))
        return web.json_response({"id": f"grp-msg-{len(state['group_messages'])}"})

    async def handle_channel_msg(request: web.Request) -> web.Response:
        body = await request.json()
        state["channel_messages"].append((request.match_info["channel_id"], body))
        return web.json_response({"id": f"ch-msg-{len(state['channel_messages'])}"})

    async def handle_stream_msg(request: web.Request) -> web.Response:
        body = await request.json()
        state["stream_shards"].append((request.match_info["openid"], body))
        return web.json_response({"id": "stream-id-001", "remain_msg_len": 1000})

    async def handle_upload(request: web.Request) -> web.Response:
        body = await request.json()
        state["uploads"].append(body)
        return web.json_response({"file_uuid": "fu-1", "file_info": "finfo-123", "ttl": 3600})

    async def handle_media_download(request: web.Request) -> web.Response:
        return web.Response(status=200, body=state["media_bytes"], content_type="image/png")

    app = web.Application()
    app.router.add_post("/app/getAppAccessToken", handle_token)
    app.router.add_get("/gateway", handle_gateway)
    app.router.add_post("/v2/users/{openid}/messages", handle_c2c_msg)
    app.router.add_post("/v2/users/{openid}/stream_messages", handle_stream_msg)
    app.router.add_post("/v2/users/{openid}/files", handle_upload)
    app.router.add_post("/v2/groups/{group_openid}/messages", handle_group_msg)
    app.router.add_post("/v2/groups/{group_openid}/files", handle_upload)
    app.router.add_post("/channels/{channel_id}/messages", handle_channel_msg)
    app.router.add_get("/media/inbound.png", handle_media_download)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    http_port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    api_base = f"http://127.0.0.1:{http_port}"
    try:
        yield api_base, state
    finally:
        ws_server.close()
        await ws_server.wait_closed()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_qq_official_bot_simulated_e2e_full_lifecycle() -> None:
    async with _mock_qq_platform() as (api_base, state):
        ingress = _FakeIngress()
        identity = _FakeIdentity()
        control = _FakeControl()
        turn_stream = _FakeTurnStreamPort()
        store = _FakeAttachmentStore()
        fake_provider = _FakeProviderClient("secret-abc")
        secret_ref = CredentialRef(path=("qq-secret.bin",))

        ctx = ChannelFactoryContext(
            snapshot_id="snap-qq-1",
            generation_id="gen-qq-1",
            boot_id="boot-qq-1",
            binding_token="bind-qq-1",
            config={
                "enabled": True,
                "app_id": "10203040",
                "client_secret": secret_ref,
                "api_base": api_base,
                "token_url": f"{api_base}/app/getAppAccessToken",
                "markdown_support": True,
                "enable_input_hint": True,
                "enable_streaming": True,
                "timeout_seconds": 10.0,
            },
            ingress=ingress,
            identity=identity,
            attachment_import=store,
            attachment_read=store,
            control=control,
            turn_stream=turn_stream,
        )

        async def _create_client(_refs: Any) -> Any:
            return fake_provider

        adapter = QQChannelAdapter(ctx, create_client=_create_client)
        adapter.attach_runtime(
            ChannelRuntimePorts(
                snapshot_id="snap-qq-1",
                generation_id="gen-qq-1",
                binding_token="bind-qq-1",
                ingress=ingress,
                identity=identity,
                attachment_import=store,
            )
        )
        adapter.attach_presentation(ChannelPresentationPorts(control=control, turn_stream=turn_stream))

        ready = await adapter.start()
        assert ready.binding_token == "bind-qq-1"
        adapter.open_admission()
        await asyncio.wait_for(state["ws_ready"].wait(), timeout=3.0)

        # 1. 推送一条 C2C 私聊消息（含 QQ 表情标签 + 图片附件）
        ext = base64.b64encode(json.dumps({"text": "开心"}).encode("utf-8")).decode("ascii")
        await state["ws_outbound"].put(
            {
                "op": 0,
                "s": 2,
                "t": "C2C_MESSAGE_CREATE",
                "d": {
                    "id": "qq-in-1",
                    "content": f'你好 <faceType=1,faceId="1",ext="{ext}">',
                    "timestamp": "2026-12-01T01:00:00+08:00",
                    "author": {"user_openid": "USER_OPENID_01"},
                    "attachments": [
                        {
                            "content_type": "image/png",
                            "filename": "shot.png",
                            "url": f"{api_base}/media/inbound.png",
                        }
                    ],
                },
            }
        )
        await asyncio.wait_for(ingress.event.wait(), timeout=3.0)
        assert len(ingress.admitted) == 1
        in_msg = ingress.admitted[0]
        assert in_msg.recipient == "c2c:USER_OPENID_01"
        assert "【表情: 开心】" in in_msg.message.content
        assert len(in_msg.message.attachments) == 1
        assert store.items[in_msg.message.attachments[0].artifact_id][1] == state["media_bytes"]
        # 验证发送了 C2C input_notify（msg_type=6）
        assert any(body.get("msg_type") == 6 for _, body in state["c2c_messages"])

        # 2. 模拟 TurnStream 驱动 QQ C2C 流式打字机（stream_messages）
        assert turn_stream.callback is not None
        await turn_stream.callback(
            TurnStreamEvent(
                presentation_id="p-1",
                kind=TurnStreamEventKind.TURN_STARTED,
                payload=TurnStartedPresentation(turn_id="turn-1", client_message_id="qq-in-1"),
            )
        )
        await turn_stream.callback(
            TurnStreamEvent(
                presentation_id="p-2",
                kind=TurnStreamEventKind.STREAM_DELTA,
                payload=StreamDeltaPresentation(turn_id="turn-1", sequence=1, text_delta="正在整理", reasoning_delta=""),
            )
        )
        await turn_stream.callback(
            TurnStreamEvent(
                presentation_id="p-3",
                kind=TurnStreamEventKind.TURN_OUTPUT_COMPLETED,
                payload=TurnOutputCompletedPresentation(turn_id="turn-1", sequence=2),
            )
        )
        assert len(state["stream_shards"]) >= 1
        assert state["stream_shards"][-1][1]["input_state"] == 10
        assert state["stream_shards"][-1][1]["content_raw"] == "正在整理"

        # 3. 随后的 deliver 应跳过已流式发完的正文，仅发送附件
        out_img = b"\xff\xd8\xff\xe0QQ-OUT"
        out_ref = await store.import_bytes(out_img, kind=AttachmentKind.IMAGE, filename="out.jpg", media_type="image/jpeg")
        before_c2c = len(state["c2c_messages"])
        receipt = await adapter.deliver(
            ProviderDeliveryRequest(
                binding_token="bind-qq-1",
                delivery_id="deliv-qq-1",
                recipient="c2c:USER_OPENID_01",
                body="正在整理",
                attachments=(out_ref,),
            )
        )
        assert receipt.status is DeliveryStatus.DELIVERED
        # 只增加了 1 条媒体消息（msg_type=7），没有重复发文本
        new_c2c = state["c2c_messages"][before_c2c:]
        assert len(new_c2c) == 1
        assert new_c2c[0][1]["msg_type"] == 7
        assert len(state["uploads"]) == 1

        # 4. 测试群 @ 与 /stop 控制指令
        ingress.event.clear()
        await state["ws_outbound"].put(
            {
                "op": 0,
                "s": 3,
                "t": "GROUP_AT_MESSAGE_CREATE",
                "d": {
                    "id": "qq-grp-1",
                    "group_openid": "GRP_OPENID_99",
                    "content": "/stop",
                    "timestamp": "2026-12-01T01:01:00+08:00",
                    "author": {"member_openid": "MEM_01"},
                },
            }
        )
        await asyncio.wait_for(control.event.wait(), timeout=3.0)
        assert control.interrupted[0].recipient == "group:GRP_OPENID_99"

        # 5. 测试独立 QQSender 主动发送到群和频道
        class _FakeReader:
            def attachments(self, _mid: str) -> tuple[AttachmentRef, ...]:
                return ()

        class _FakeCatalog:
            def reader(self, _sid: str) -> _FakeReader:
                return _FakeReader()

        async with aiohttp.ClientSession() as http:
            qq_client = QQBotClient(
                http,
                app_id="10203040",
                client_secret="secret-abc",
                api_base=api_base,
                token_url=f"{api_base}/app/getAppAccessToken",
            )
            sender = QQSender(
                qq_client,
                markdown_support=False,
                catalog=_FakeCatalog(),  # type: ignore[arg-type]
                artifacts=store,  # type: ignore[arg-type]
            )
            msg = Message(
                message_id="m-qq-pro-1",
                session_id="qq:group:GRP_OPENID_99",
                seq=1,
                recorded_at=datetime.now(timezone.utc),
                author="assistant",
                source="scheduler",
                body=Input(parts=(ContentPart(kind="text", value="**早报**：今天天气不错"),)),
            )
            res_grp = await sender.send("k-grp", "group:GRP_OPENID_99", msg)
            assert res_grp.status == "delivered"
            assert state["group_messages"][-1][1]["content"] == "早报：今天天气不错"

            res_ch = await sender.send("k-ch", "channel:CH_555", msg)
            assert res_ch.status == "delivered"
            assert state["channel_messages"][-1][0] == "CH_555"

        # 6. 验证干净停机
        stop_receipt = await adapter.stop()
        assert stop_receipt.resources_closed is True
        assert turn_stream.sub.closed is True
        assert fake_provider.closed is True

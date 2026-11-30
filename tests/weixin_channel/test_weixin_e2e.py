"""微信个人号（iLink ClawBot）单元测试与全链路本地模拟 E2E 验证。"""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

from aiohttp import web
import pytest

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
)
from plugins.ledger.contract import ContentPart, Input, Message
from plugins.weixin_channel.channel import WeixinChannelAdapter
from plugins.weixin_channel.client import (
    ILinkClient,
    ILinkConfig,
    is_ilink_host,
    is_trusted_ilink_base_url,
)
from plugins.weixin_channel.context_cache import ContextTokenCache, bot_scope_for_token
from plugins.weixin_channel.crypto import (
    decrypt_aes_ecb,
    encode_aes_key_for_send,
    encrypt_aes_ecb,
    parse_aes_key,
)
from plugins.weixin_channel.markdown_filter import StreamingMarkdownFilter, filter_markdown, split_text
from plugins.weixin_channel.qr_svg import encode_qr_matrix, render_qr_svg_data_url
from plugins.weixin_sender.sender import WeixinSender


# ---- 1. 纯函数与协议细节测试 ----


def test_aes_128_ecb_fips197_and_roundtrip() -> None:
    # NIST FIPS-197 Appendix B 向量
    key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
    pt = bytes.fromhex("3243f6a8885a308d313198a2e0370734")
    expected_block = bytes.fromhex("3925841d02dc09fbdc118597196a0b32")
    ct = encrypt_aes_ecb(pt, key)
    assert ct[:16] == expected_block
    assert decrypt_aes_ecb(ct, key) == pt

    # 任意长度与空字节往返
    for sample in (b"", b"hello weixin", b"x" * 16, b"y" * 1024):
        assert decrypt_aes_ecb(encrypt_aes_ecb(sample, key), key) == sample

    # parse_aes_key 兼容 16B raw 与 32-char hex
    raw_b64 = base64.b64encode(key).decode("ascii")
    hex_b64 = encode_aes_key_for_send(key)
    assert parse_aes_key(raw_b64) == key
    assert parse_aes_key(hex_b64) == key


def test_markdown_filter_matches_memoh_rules() -> None:
    src = (
        "##### 五级标题\n"
        "###### 六级标题\n"
        "保留 **粗体** 和 *english* 以及 ***bold-italic***\n"
        "剥离 *中文斜体* 和 ***中文粗斜*** 以及 _下划线中文_\n"
        "移除图片 ![示例](https://example.com/a.png) 后继续\n"
        "```python\n"
        "# *代码块内中文保持原样*\n"
        "```\n"
    )
    out = filter_markdown(src)
    assert "##### " not in out
    assert "###### " not in out
    assert "五级标题" in out
    assert "**粗体**" in out
    assert "*english*" in out
    assert "***bold-italic***" in out
    assert "剥离 中文斜体 和 中文粗斜 以及 下划线中文" in out
    assert "![示例]" not in out
    assert "移除图片  后继续" in out
    assert "# *代码块内中文保持原样*" in out

    # 流式逐字喂入与整段过滤等价
    sf = StreamingMarkdownFilter()
    streamed = "".join(sf.feed(ch) for ch in src) + sf.flush()
    assert streamed == out
    assert len(split_text("a\n\n" + "b" * 4500, limit=4000)) == 2


def test_qr_svg_data_url_and_v7_alignment() -> None:
    url = render_qr_svg_data_url("https://liteapp.weixin.qq.com/q/test-qr-token")
    assert url.startswith("data:image/svg+xml;base64,")
    svg = base64.b64decode(url.split(",", 1)[1]).decode("utf-8")
    assert "<svg" in svg and "<rect" in svg

    # Version 7 (120 bytes -> 45x45): alignment centers at (6, 22) and (22, 6) must be placed
    m7 = encode_qr_matrix("https://liteapp.weixin.qq.com/q/" + "A" * 88)
    assert len(m7) == 45
    for ar, ac in ((6, 22), (22, 6), (22, 22), (38, 38)):
        assert m7[ar][ac] is True
        assert m7[ar - 1][ac] is False
        assert m7[ar - 2][ac] is True

    # Host / URL trust boundaries
    assert is_ilink_host("sz.ilinkai.weixin.qq.com") is True
    assert is_ilink_host("evil.example.com") is False
    assert is_ilink_host("127.0.0.1:8080", allow_localhost=True) is True
    assert is_ilink_host("127.0.0.1:8080", allow_localhost=False) is False
    assert is_trusted_ilink_base_url("https://ilinkai.weixin.qq.com") is True
    assert is_trusted_ilink_base_url("https://evil.example.com") is False
    assert is_trusted_ilink_base_url("http://127.0.0.1:9999", allow_localhost=True) is True


def test_context_cache_bot_isolation_and_readonly(tmp_path: Path) -> None:
    store = tmp_path / "context_tokens.json"
    c1 = ContextTokenCache(store_path=store, bot_scope=bot_scope_for_token("tok-bot-1"))
    c1.put("u1@im.wechat", "ctx-1")
    reader_same = ContextTokenCache(store_path=store, bot_scope=bot_scope_for_token("tok-bot-1"), read_only=True)
    reader_other = ContextTokenCache(store_path=store, bot_scope=bot_scope_for_token("tok-bot-2"), read_only=True)
    assert reader_same.get("u1@im.wechat") == "ctx-1"
    assert reader_other.get("u1@im.wechat") is None
    # Writer updates token; read_only reader reloads fresh value
    c1.put("u1@im.wechat", "ctx-2")
    assert reader_same.get("u1@im.wechat") == "ctx-2"


# ---- 2. 本地模拟 iLink + CDN 服务端与 Akashic 桩 ----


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
        art_id = f"art-{self._seq}"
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
async def _mock_ilink_server() -> Any:
    """本地模拟腾讯 iLink API + 加密 CDN 服务器。"""
    state: dict[str, Any] = {
        "notifystart": 0,
        "notifystop": 0,
        "sent_messages": [],
        "typing_calls": [],
        "uploaded_cipher": {},
        "download_blobs": {},
        "pending_updates": [],
        "qr_polls": 0,
        "last_upload_aes_hex": "",
    }

    async def handle_qr_start(request: web.Request) -> web.Response:
        return web.json_response(
            {
                "qrcode": "qr-token-123",
                "qrcode_img_content": "https://liteapp.weixin.qq.com/q/qr-token-123",
            }
        )

    async def handle_qr_status(request: web.Request) -> web.Response:
        state["qr_polls"] += 1
        step = state["qr_polls"]
        if step == 1:
            return web.json_response({"status": "scaned"})
        if step == 2:
            return web.json_response({"status": "need_verifycode"})
        return web.json_response(
            {
                "status": "confirmed",
                "bot_token": "ilink-token-xyz",
                "baseurl": f"http://127.0.0.1:{site_port}",
                "ilink_bot_id": "bot-001",
            }
        )

    async def handle_notify_start(request: web.Request) -> web.Response:
        state["notifystart"] += 1
        return web.json_response({"ret": 0})

    async def handle_notify_stop(request: web.Request) -> web.Response:
        state["notifystop"] += 1
        return web.json_response({"ret": 0})

    async def handle_getupdates(request: web.Request) -> web.Response:
        if state["pending_updates"]:
            batch = list(state["pending_updates"])
            state["pending_updates"].clear()
            return web.json_response({"ret": 0, "msgs": batch, "get_updates_buf": "buf-2"})
        await asyncio.sleep(0.05)
        return web.json_response({"ret": 0, "msgs": [], "get_updates_buf": "buf-2"})

    async def handle_getconfig(request: web.Request) -> web.Response:
        return web.json_response({"ret": 0, "typing_ticket": "ticket-abc"})

    async def handle_sendtyping(request: web.Request) -> web.Response:
        body = await request.json()
        state["typing_calls"].append(body)
        return web.json_response({"ret": 0})

    async def handle_sendmessage(request: web.Request) -> web.Response:
        body = await request.json()
        state["sent_messages"].append(body)
        return web.json_response({"ret": 0, "message_id": f"wx-out-{len(state['sent_messages'])}"})

    async def handle_getuploadurl(request: web.Request) -> web.Response:
        body = await request.json()
        state["last_upload_aes_hex"] = body.get("aeskey", "")
        return web.json_response({"upload_param": "up-param-1"})

    async def handle_cdn_upload(request: web.Request) -> web.Response:
        data = await request.read()
        filekey = request.query.get("filekey", "k")
        state["uploaded_cipher"][filekey] = data
        return web.Response(status=200, headers={"x-encrypted-param": f"dl-{filekey}"})

    async def handle_cdn_download(request: web.Request) -> web.Response:
        eqp = request.query.get("encrypted_query_param", "")
        blob = state["download_blobs"].get(eqp)
        if blob is None:
            return web.Response(status=404)
        return web.Response(status=200, body=blob)

    app = web.Application()
    app.router.add_post("/ilink/bot/get_bot_qrcode", handle_qr_start)
    app.router.add_get("/ilink/bot/get_qrcode_status", handle_qr_status)
    app.router.add_post("/ilink/bot/msg/notifystart", handle_notify_start)
    app.router.add_post("/ilink/bot/msg/notifystop", handle_notify_stop)
    app.router.add_post("/ilink/bot/getupdates", handle_getupdates)
    app.router.add_post("/ilink/bot/getconfig", handle_getconfig)
    app.router.add_post("/ilink/bot/sendtyping", handle_sendtyping)
    app.router.add_post("/ilink/bot/sendmessage", handle_sendmessage)
    app.router.add_post("/ilink/bot/getuploadurl", handle_getuploadurl)
    app.router.add_post("/c2c/upload", handle_cdn_upload)
    app.router.add_get("/c2c/download", handle_cdn_download)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    site_port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    base_url = f"http://127.0.0.1:{site_port}"
    try:
        yield base_url, state
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_weixin_simulated_e2e_full_lifecycle(tmp_path: Path) -> None:
    async with _mock_ilink_server() as (base_url, state):
        # 1. 验证 QR 登录状态流转
        import aiohttp

        async with aiohttp.ClientSession() as http:
            client = ILinkClient(http)
            qr = await client.fetch_qr_code(base_url)
            assert qr["qrcode"] == "qr-token-123"
            s1 = await client.poll_qr_status(base_url, "qr-token-123")
            assert s1["status"] == "scanned"
            s2 = await client.poll_qr_status(base_url, "qr-token-123")
            assert s2["status"] == "need_verifycode"
            s3 = await client.poll_qr_status(base_url, "qr-token-123", verify_code="8899")
            assert s3["status"] == "confirmed"
            assert s3["bot_token"] == "ilink-token-xyz"

        # 2. 准备一条含引用消息与 AES-128-ECB 加密图片的入站消息
        inbound_img = b"\x89PNG\r\n\x1a\nFAKE-PNG-DATA"
        inbound_key = bytes.fromhex("00112233445566778899aabbccddeeff")
        state["download_blobs"]["eqp-in-1"] = encrypt_aes_ecb(inbound_img, inbound_key)
        state["pending_updates"].append(
            {
                "seq": 1,
                "message_id": 10001,
                "from_user_id": "owner@im.wechat",
                "session_id": "sess-1",
                "create_time_ms": 1796000000000,
                "context_token": "ctx-tok-001",
                "item_list": [
                    {
                        "type": 1,
                        "text_item": {"text": "帮我看看这张图"},
                        "ref_msg": {
                            "title": "花月",
                            "message_item": {"type": 1, "msg_id": "999", "text_item": {"text": "之前的上下文"}},
                        },
                    },
                    {
                        "type": 2,
                        "image_item": {
                            "aeskey": inbound_key.hex(),
                            "media": {"encrypt_query_param": "eqp-in-1"},
                        },
                    },
                ],
            }
        )

        ingress = _FakeIngress()
        identity = _FakeIdentity()
        control = _FakeControl()
        store = _FakeAttachmentStore()
        fake_provider = _FakeProviderClient("ilink-token-xyz")
        token_ref = CredentialRef(path=("cred.bin",))

        ctx = ChannelFactoryContext(
            snapshot_id="snap-1",
            generation_id="gen-1",
            boot_id="boot-1",
            binding_token="bind-wx-1",
            config={
                "enabled": True,
                "token": token_ref,
                "base_url": base_url,
                "cdn_base_url": f"{base_url}/c2c",
                "poll_timeout_seconds": 5,
                "enable_typing": True,
            },
            ingress=ingress,
            identity=identity,
            attachment_import=store,
            attachment_read=store,
            control=control,
            data_root=tmp_path,
        )

        async def _create_client(_refs: Any) -> Any:
            return fake_provider

        adapter = WeixinChannelAdapter(ctx, create_client=_create_client)
        adapter.attach_runtime(
            ChannelRuntimePorts(
                snapshot_id="snap-1",
                generation_id="gen-1",
                binding_token="bind-wx-1",
                ingress=ingress,
                identity=identity,
                attachment_import=store,
            )
        )
        adapter.attach_presentation(ChannelPresentationPorts(control=control, turn_stream=None))

        ready = await adapter.start()
        assert ready.binding_token == "bind-wx-1"
        adapter.open_admission()

        # 3. 等待入站消息被接纳
        await asyncio.wait_for(ingress.event.wait(), timeout=3.0)
        assert len(ingress.admitted) == 1
        admitted = ingress.admitted[0]
        assert admitted.recipient == "owner@im.wechat"
        assert "[引用 花月] 之前的上下文" in admitted.message.content
        assert "帮我看看这张图" in admitted.message.content
        assert len(admitted.message.attachments) == 1
        imported_ref = admitted.message.attachments[0]
        assert store.items[imported_ref.artifact_id][1] == inbound_img
        assert state["notifystart"] == 1
        assert any(call.get("status") == 1 for call in state["typing_calls"])

        # 4. 测试 /stop 控制指令走 control.interrupt
        state["pending_updates"].append(
            {
                "seq": 2,
                "message_id": 10002,
                "from_user_id": "owner@im.wechat",
                "context_token": "ctx-tok-002",
                "item_list": [{"type": 1, "text_item": {"text": "/stop"}}],
            }
        )
        await asyncio.wait_for(control.event.wait(), timeout=3.0)
        assert len(control.interrupted) == 1

        # 5. 测试出站 deliver（Markdown 过滤 + 加密图片上传 + 取消 typing）
        out_img = b"\xff\xd8\xff\xe0OUTBOUND-JPEG"
        out_ref = await store.import_bytes(
            out_img,
            kind=AttachmentKind.IMAGE,
            filename="reply.jpg",
            media_type="image/jpeg",
        )
        receipt = await adapter.deliver(
            ProviderDeliveryRequest(
                binding_token="bind-wx-1",
                delivery_id="deliv-1",
                recipient="owner@im.wechat",
                body="##### 标题\n收到，*中文斜体* 已处理，**重点保留**！",
                attachments=(out_ref,),
            )
        )
        assert receipt.status is DeliveryStatus.DELIVERED
        assert len(receipt.provider_ids) == 2
        sent_text = state["sent_messages"][0]["msg"]["item_list"][0]["text_item"]["text"]
        assert "##### " not in sent_text
        assert "*中文斜体*" not in sent_text
        assert "中文斜体" in sent_text
        assert "**重点保留**" in sent_text
        assert state["sent_messages"][0]["msg"]["context_token"] == "ctx-tok-002"
        assert any(call.get("status") == 2 for call in state["typing_calls"])

        # 验证上传到 CDN 的密文能用上报的 aeskey 完美还原回原始字节
        assert len(state["uploaded_cipher"]) == 1
        uploaded_ct = next(iter(state["uploaded_cipher"].values()))
        decrypted = decrypt_aes_ecb(uploaded_ct, bytes.fromhex(state["last_upload_aes_hex"]))
        assert decrypted == out_img

        # 6. 验证独立 WeixinSender 复用持久化 context_tokens.json 主动发送
        cache = ContextTokenCache(
            store_path=tmp_path / "context_tokens.json",
            bot_scope=bot_scope_for_token("ilink-token-xyz"),
            read_only=True,
        )
        assert cache.get("owner@im.wechat") == "ctx-tok-002"

        class _FakeReader:
            def attachments(self, _mid: str) -> tuple[AttachmentRef, ...]:
                return ()

            def page(self, limit: int = 30) -> Any:
                return type("P", (), {"messages": ()})()

        class _FakeCatalog:
            def reader(self, _sid: str) -> _FakeReader:
                return _FakeReader()

        async with aiohttp.ClientSession() as http:
            sender = WeixinSender(
                http,
                ILinkConfig(
                    token="ilink-token-xyz",
                    base_url=base_url,
                    cdn_base_url=f"{base_url}/c2c",
                ),
                _FakeCatalog(),  # type: ignore[arg-type]
                store,  # type: ignore[arg-type]
                context_token_store=tmp_path / "context_tokens.json",
            )
            msg = Message(
                message_id="m-proactive-1",
                session_id="weixin:owner@im.wechat",
                seq=1,
                recorded_at=datetime.now(timezone.utc),
                author="assistant",
                source="scheduler",
                body=Input(parts=(ContentPart(kind="text", value="定时提醒：*喝水*"),)),
            )
            send_res = await sender.send("k1", "owner@im.wechat", msg)
            assert send_res.status == "delivered"
            assert len(send_res.provider_ids) == 1

        # 7. 验证干净停机与 notifystop
        stop_receipt = await adapter.stop()
        assert stop_receipt.resources_closed is True
        assert state["notifystop"] == 1
        assert fake_provider.closed is True

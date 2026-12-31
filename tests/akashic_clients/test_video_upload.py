"""聊天上传经过真实 HTTP 路由、存储和 Range 读取，使用临时工作区。"""
import asyncio
import hashlib
from contextlib import closing

import httpx
import pytest

from plugins.akashic_clients import web_chat
from plugins.akashic_clients.chat_api import create_chat_app
from plugins.ledger.artifact_services import ArtifactRead
from plugins.ledger.artifact_store import ArtifactStore
from plugins.ledger.attachments import ChannelAttachmentArtifactStore
from plugins.ledger.contract import AttachmentKind, MAX_ATTACHMENT_BYTES, MAX_VIDEO_BYTES
from plugins.models.content import load_artifacts


@pytest.fixture
async def chat(tmp_path):
    with closing(ArtifactStore(tmp_path / "sessions.db")) as metadata:
        store = ChannelAttachmentArtifactStore(workspace=tmp_path, metadata_store=metadata)
        channel = web_chat.WebChatChannel()
        app = create_chat_app(workspace=tmp_path, channel=channel, artifact_store=store)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://chat") as client:
            yield client, store, channel


async def test_large_video_stream_and_range(chat):
    client, store, _ = chat
    digest = hashlib.sha256()
    block = bytes(1024 * 1024)

    async def chunks():
        # 跨块的容器头。web_shell 转发时不带 Content-Length。
        for chunk in (b"\0\0\0\x20ft", b"ypisom", *([block] * 50), b"tail"):
            digest.update(chunk)
            yield chunk

    response = await client.post("/api/chat/uploads?filename=screen.MP4", content=chunks())
    assert response.status_code == 200
    receipt = response.json()
    ref, = store.resolve_refs((receipt["artifact_id"],))
    assert ref.size_bytes == MAX_ATTACHMENT_BYTES + 16
    assert ref.kind == AttachmentKind.FILE and ref.media_type == "video/mp4"
    assert ref.sha256 == digest.hexdigest()
    url = receipt["upload_url"]
    tail = await client.get(url, headers={"Range": "bytes=-4"})
    assert tail.status_code == 206 and tail.content == b"tail"
    assert tail.headers["content-range"] == f"bytes {ref.size_bytes - 4}-{ref.size_bytes - 1}/{ref.size_bytes}"
    assert (await client.get(url, headers={"Range": f"bytes={ref.size_bytes}-"})).status_code == 416
    assert (await client.get(url, headers={"If-None-Match": tail.headers["etag"]})).status_code == 304

    async def unexpected_read(_ref):
        pytest.fail("视频只能投影附件元数据")

    view = await load_artifacts(ArtifactRead(unexpected_read), (ref,), accepts_images=True,
                                accepts_audio=True, current_artifact_ids=frozenset({ref.artifact_id}))
    assert len(view[ref.artifact_id]) == 1 and "video/mp4" in view[ref.artifact_id][0]["text"]


async def test_limits_and_cleanup(chat, tmp_path, monkeypatch):
    client, _, channel = chat
    for name, limit in (("record.mov", MAX_VIDEO_BYTES), ("file.zip", MAX_ATTACHMENT_BYTES)):
        response = await client.post(f"/api/chat/uploads?filename={name}", headers={"Content-Length": str(limit + 1)})
        assert response.status_code == 413
        assert f"{limit // 1024**2} MiB" in response.json()["detail"]

    monkeypatch.setattr(web_chat, "MAX_VIDEO_BYTES", 8)

    async def overflow():
        yield b"12345678"
        yield b"9"
        pytest.fail("超限后仍在读取")

    assert (await client.post("/api/chat/uploads?filename=x.mp4", content=overflow())).status_code == 413
    assert (await client.post("/api/chat/uploads?filename=x.mp4", content=b"")).status_code == 400

    async def cancelled():
        yield b"data"
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await channel.save_upload_stream(cancelled(), "x.mp4")
    assert not list((tmp_path / "uploads/artifacts").iterdir())


@pytest.mark.parametrize("mime", ["audio/webm", "video/webm"])
async def test_webm_audio_and_video(chat, mime):
    client, _, _ = chat
    data = b"\x1a\x45\xdf\xa3\x9f\x42\x82\x84webm"
    result = await client.post("/api/chat/uploads?filename=x.webm", content=data, headers={"Content-Type": mime})
    assert result.json()["media_type"] == mime
    full = await client.get(result.json()["upload_url"])
    assert full.status_code == 200 and full.content == data


async def test_renaming_a_large_file_does_not_bypass_the_limit(chat, tmp_path):
    client, _, _ = chat

    async def chunks():
        block = bytes(1024 * 1024)
        for _ in range(50):
            yield block
        yield b"x"

    response = await client.post("/api/chat/uploads?filename=fake.mp4", content=chunks())
    assert response.status_code == 400
    assert "视频格式不符" in response.json()["detail"]
    assert not list((tmp_path / "uploads/artifacts").iterdir())

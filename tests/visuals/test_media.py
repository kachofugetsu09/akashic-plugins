"""多媒体内联、Host Bridge 读取及聊天附件的预检合同。"""
import base64
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from plugins.host_execution.contract import FILES, FileChunk, FileError
from plugins.visuals import dashboard, plugin


ROOT = Path(plugin.__file__).parent
pytestmark = pytest.mark.asyncio


async def test_placeholders_and_mime(tmp_path):
    media = {"unused": "/missing"}
    for name in ("声.wav", "声.webp", "clip.mp4"):
        file = tmp_path / name
        file.write_bytes(b"demo")
        media[name] = str(file)
    html = "{{media:声.wav}} media://声.webp media://clip.mp4 {{media:声.wav}} media://clip.mp4x"
    result = await plugin._inline_media(html, media)
    assert result.split() == [
        "data:audio/wav;base64,ZGVtbw==", "data:image/webp;base64,ZGVtbw==",
        "data:video/mp4;base64,ZGVtbw==", "data:audio/wav;base64,ZGVtbw==", "media://clip.mp4x",
    ]


@pytest.mark.parametrize("transcode", [False, True])
async def test_lossless_audio(tmp_path, monkeypatch, transcode):
    path = tmp_path / "demo.WAV"
    data = b"x" * 65537
    path.write_bytes(data)
    if transcode:
        convert = AsyncMock(return_value=b"mp3")
        monkeypatch.setattr(plugin, "_transcode_audio_to_mp3", convert)
    else:
        monkeypatch.setattr(plugin.shutil, "which", lambda name: None)
    uri = await plugin._inline_media("media://a {{media:a}}", {"a": str(path)})
    if transcode:
        convert.assert_awaited_once_with(data)
    mime, raw = ("mpeg", b"mp3") if transcode else ("wav", data)
    assert uri.split() == [f"data:audio/{mime};base64,{base64.b64encode(raw).decode()}"] * 2


@pytest.mark.parametrize("last", [FileChunk(b"b", "a.png", 2, "v"), FileChunk(b"", "a.png", 2, "v"), FileError("读取失败")])
async def test_bridge_uses_version_and_rejects_partial_reads(tmp_path, last):
    read = AsyncMock(side_effect=[FileChunk(b"a", "a.png", 2, "v"), last])

    @asynccontextmanager
    async def reader():
        yield SimpleNamespace(read=read)

    ctx = SimpleNamespace(borrow=lambda key: nullcontext({FILES: SimpleNamespace(bytes=reader)}[key]))
    renderer = plugin.VisualRendererService(AsyncMock(), ROOT, ctx)
    path = str(tmp_path / "host-only")
    result = await renderer.render(title="图", summary="图", html='<img src="media://a">',
                                   media={"a": path}, skip_preflight=True)
    read.assert_awaited_with(path, offset=1, version="v")
    if isinstance(last, FileError) or not last.data:
        assert not result.ok and "media['a']" in result.error
    else:
        assert result.ok and '<img src="data:image/png;base64,YWI=">' in result.document


async def test_tool_saves_preflighted_document(tmp_path, monkeypatch):
    preview = AsyncMock()
    preview.check.return_value = b"png"
    artifacts = AsyncMock()
    artifacts.import_source.return_value = SimpleNamespace(artifact_id="test")
    tool = plugin.VisualTool(plugin.VisualRendererService(preview, ROOT), artifacts, tmp_path)
    audio = tmp_path / "voice.wav"
    audio.write_bytes(b"test")
    args = dict(title="试听", summary="测试", html='<audio controls src="{{media:a}}"></audio>', media={"a": str(audio)})
    await tool.invoke("test", args)
    saved = next(tmp_path.glob("*.html")).read_text()
    preview.check.assert_awaited_once_with(saved)
    assert '<audio controls src="data:audio/wav;base64,dGVzdA=="></audio>' in saved
    assert "Content-Security-Policy" not in saved
    monkeypatch.setattr(plugin, "_MAX_DOCUMENT_BYTES", 10)
    await tool.invoke("oversize", args)
    audio.unlink()
    await tool.invoke("missing", args)
    preview.check.assert_awaited_once()
    assert len(list(tmp_path.glob("*.html"))) == 1


async def test_frame_headers():
    app = FastAPI()
    dashboard.register_frame(app, SimpleNamespace(plugin_dir=ROOT))
    with TestClient(app) as client:
        response = client.get("/visuals/frame.html")
    policy = response.headers["content-security-policy"]
    assert "sandbox" not in policy and "Content-Security-Policy" not in response.text
    for source in ("media", "img", "script", "connect"):
        assert f"{source}-src * data: blob:" in policy

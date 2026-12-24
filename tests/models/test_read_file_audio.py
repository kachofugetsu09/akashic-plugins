# pyright: reportPrivateUsage=false
from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import io
from pathlib import Path
import struct
from typing import Any, cast
import wave

import pytest

from agent.plugin_composition import Context
from plugins.codex.responses import _responses_input, _responses_lite_input
from plugins.files.files import FileTool
from plugins.files.filesystem import ReadFileTool
from plugins.host_execution.bridge.filesystem import ReadFileOperation
from plugins.host_execution.bridge.protocol import decode_file_result, encode_file_result
from plugins.host_execution.contract import FileAudio, FileError, Files, FileOperation
from plugins.ledger.artifact_store import ArtifactStore
from plugins.ledger.attachments import ChannelAttachmentArtifactStore, _verified_attachment_type
from plugins.ledger.contract import (
    ARTIFACT_IMPORT,
    AttachmentKind,
    AttachmentRef,
    MAX_AUDIO_FILE_BYTES,
    detect_supported_audio_mime,
    encode_audio_bytes,
)
from plugins.models.content import load_artifacts
from plugins.models.contract import (
    AUDIO_TOKENS,
    CapabilitySources,
    ModelCapabilities,
    estimate_tokens,
    message_size,
)
from plugins.models.model_settings_http import UpdateModelPayload
from plugins.models.modelsdev_capabilities import resolve_catalog_capabilities
from plugins.models.settings import AddConnection, AddModel, UpdateModel
from plugins.models.store import ModelsStore


def _wav_bytes(duration_ms: int = 50, sample_rate: int = 8000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(b"\x00\x00" * int(sample_rate * duration_ms / 1000))
    return buf.getvalue()


def test_detect_supported_audio_mime_and_disambiguation() -> None:
    wav = _wav_bytes()
    assert detect_supported_audio_mime(wav[:128], filename="clip.wav") == "audio/wav"
    assert detect_supported_audio_mime(b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 16, filename="pic.webp") is None
    assert detect_supported_audio_mime(b"ID3\x04\x00\x00\x00\x00\x00\x00", filename="clip.mp3") == "audio/mpeg"
    # Raw MPEG-1 Layer III frame sync requires .mp3 or declared audio/mpeg, rejects ADTS AAC.
    assert detect_supported_audio_mime(b"\xff\xfb\x90\x00", filename="raw.mp3") == "audio/mpeg"
    assert detect_supported_audio_mime(b"\xff\xfb\x90\x00", filename="random.bin") is None
    assert detect_supported_audio_mime(b"\xff\xf1\x50\x80", filename="aac.mp3") is None
    assert detect_supported_audio_mime(b"OggS\x00\x02" + b"\x00" * 16, filename="voice.ogg") == "audio/ogg"
    assert detect_supported_audio_mime(b"OggS\x00\x02" + b"\x00" * 16, filename="video.ogv") is None
    assert detect_supported_audio_mime(b"\x00\x00\x00\x20ftypM4A ", filename="voice.m4a") == "audio/mp4"
    assert detect_supported_audio_mime(b"\x00\x00\x00\x20ftypisom", filename="voice.m4a") == "audio/mp4"
    assert detect_supported_audio_mime(b"\x00\x00\x00\x20ftypisom", filename="video.mp4") is None
    ebml_webm = b"\x1a\x45\xdf\xa3\x9f\x42\x82\x84webm\x00\x00"
    assert detect_supported_audio_mime(ebml_webm, filename="mic.webm") == "audio/webm"
    assert detect_supported_audio_mime(ebml_webm, filename="movie.mkv") is None


def test_verified_attachment_type_handles_audio() -> None:
    wav = _wav_bytes()
    assert _verified_attachment_type(AttachmentKind.FILE, None, wav[:128], filename="clip.wav") == (
        AttachmentKind.FILE,
        "audio/wav",
    )
    assert _verified_attachment_type(AttachmentKind.FILE, "video/webm", b"\x1a\x45\xdf\xa3\x9f\x42\x82\x84webm", filename="audio.webm") == (
        AttachmentKind.FILE,
        "audio/webm",
    )
    assert _verified_attachment_type(AttachmentKind.FILE, "audio/wav", b"\x00\x01\x02\x03", filename="bad.wav") == (
        AttachmentKind.FILE,
        None,
    )


def test_read_from_disk_and_host_bridge_roundtrip(tmp_path: Path) -> None:
    wav_path = tmp_path / "sample.wav"
    wav_data = _wav_bytes()
    _ = wav_path.write_bytes(wav_data)

    backend = ReadFileOperation(allowed_dir=tmp_path, enable_bridge=False)
    result = backend.read_from_disk(str(wav_path))
    assert isinstance(result, FileAudio)
    assert result.mime_type == "audio/wav"
    assert result.data == wav_data

    decoded = decode_file_result(encode_file_result(result))
    assert decoded == result

    # Oversized audio returns FileError instead of crashing or misreading as text.
    big_wav = tmp_path / "huge.wav"
    _ = big_wav.write_bytes(
        b"RIFF" + struct.pack("<I", MAX_AUDIO_FILE_BYTES + 100) + b"WAVE" + b"\x00" * (MAX_AUDIO_FILE_BYTES + 1)
    )
    err = backend.read_from_disk(str(big_wav))
    assert isinstance(err, FileError)


@dataclass
class _MemLease:
    ref: AttachmentRef
    payload: bytes

    async def read_bytes(self, *, max_bytes: int) -> bytes:
        assert len(self.payload) <= max_bytes
        return self.payload

    async def read_chunk(self, *, offset: int, max_bytes: int) -> bytes:
        return self.payload[offset : offset + max_bytes]

    async def aclose(self) -> None:
        return None


class _MemReader:
    def __init__(self, items: dict[str, tuple[AttachmentRef, bytes]]) -> None:
        self._items = items

    async def acquire(self, ref: AttachmentRef) -> _MemLease:
        stored_ref, raw = self._items[ref.artifact_id]
        assert stored_ref == ref
        return _MemLease(ref, raw)


@pytest.mark.asyncio
async def test_load_artifacts_and_token_measurement() -> None:
    wav = _wav_bytes()
    mime, expected_uri = encode_audio_bytes(wav, filename="clip.wav")
    assert mime == "audio/wav"

    ref = AttachmentRef(
        artifact_id="aud1",
        kind=AttachmentKind.FILE,
        filename="clip.wav",
        media_type="audio/wav",
        size_bytes=len(wav),
        sha256=hashlib.sha256(wav).hexdigest(),
    )
    reader = _MemReader({"aud1": (ref, wav)})

    accepted = await load_artifacts(
        reader,
        [ref],
        accepts_images=False,
        accepts_audio=True,
        current_artifact_ids=frozenset({"aud1"}),
    )
    blocks = accepted["aud1"]
    assert len(blocks) == 2
    assert blocks[1] == {"type": "input_audio", "audio_url": expected_uri}

    rejected = await load_artifacts(
        reader,
        [ref],
        accepts_images=False,
        accepts_audio=False,
        current_artifact_ids=frozenset({"aud1"}),
    )
    assert len(rejected["aud1"]) == 1
    assert "不支持音频输入" in str(rejected["aud1"][0]["text"])

    big_audio_url = "data:audio/wav;base64," + base64.b64encode(b"\x00" * 100_000).decode("ascii")
    chars, media_tokens = message_size(
        {"role": "tool", "tool_call_id": "call_1", "content": [{"type": "input_audio", "audio_url": big_audio_url}]}
    )
    assert media_tokens == AUDIO_TOKENS
    assert chars < 1000
    assert estimate_tokens(
        [{"role": "tool", "tool_call_id": "call_1", "content": [{"type": "input_audio", "audio_url": big_audio_url}]}],
        chars_per_token=4,
    ) < AUDIO_TOKENS + 500


def test_codex_responses_splits_and_forwards_tool_input_audio() -> None:
    audio_url = "data:audio/wav;base64,QQ=="
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "听一下这段"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_aud", "function": {"name": "read_file", "arguments": '{"path":"a.wav"}'}},
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_aud",
            "content": [
                {"type": "text", "text": "[已读取音频文件 a.wav]"},
                {"type": "input_audio", "audio_url": audio_url},
            ],
        },
    ]
    items, _ = _responses_input(messages, "sys", ())
    assert items[1]["type"] == "function_call"
    assert items[2] == {
        "type": "function_call_output",
        "call_id": "call_aud",
        "output": "[已读取音频文件 a.wav]",
    }
    assert items[3]["role"] == "user"
    assert items[3]["content"] == [
        {"type": "input_text", "text": "工具结果 call_aud 的音频"},
        {"type": "input_audio", "audio_url": audio_url},
    ]
    lite = _responses_lite_input(items, "sys", [])
    assert lite[-1]["content"][1] == {"type": "input_audio", "audio_url": audio_url}


def test_models_store_update_audio_modality_and_catalog(tmp_path: Path, request: pytest.FixtureRequest) -> None:
    store = ModelsStore(tmp_path / "models.sqlite3", tmp_path / "backup")
    request.addfinalizer(store.close)
    store.initialize()
    rev = store.add_connection(
        AddConnection(
            expected_revision=0,
            connection_id="conn-1",
            name="Codex",
            driver_id="codex",
            endpoint="https://chatgpt.com/backend-api/codex",
            auth_identity="acct-1",
            credential={"api_key": "test-key"},
        )
    )
    rev = store.add_model(
        AddModel(
            expected_revision=rev,
            model_id="m-1",
            connection_id="conn-1",
            kind="chat",
            model="gpt-6.3-astra",
            capabilities=ModelCapabilities(input_modalities=("text", "image")),
            capability_sources=CapabilitySources(input_modalities="provider"),
        )
    )
    rev = store.update_model(
        UpdateModel(
            expected_revision=rev,
            model_id="m-1",
            context_window=272000,
            max_output_tokens=128000,
            image_input=True,
            audio_input=True,
        )
    )
    snap = store.read_snapshot()
    assert snap is not None
    assert set(snap.models["m-1"].capabilities.input_modalities) == {"text", "image", "audio"}
    assert snap.models["m-1"].capability_sources.input_modalities == "user"

    # Legacy UpdateModelPayload without audio_input preserves existing audio modality.
    legacy = UpdateModelPayload.model_validate(
        {
            "type": "update_model",
            "expected_revision": rev,
            "model_id": "m-1",
            "context_window": 272000,
            "max_output_tokens": 128000,
            "image_input": False,
        }
    )
    assert legacy.audio_input is None
    _ = store.update_model(
        UpdateModel(
            expected_revision=rev,
            model_id="m-1",
            context_window=272000,
            max_output_tokens=128000,
            image_input=False,
            audio_input=legacy.audio_input,
        )
    )
    snap = store.read_snapshot()
    assert snap is not None
    assert snap.models["m-1"].capabilities.input_modalities == ("text", "audio")

    resolved = resolve_catalog_capabilities(
        "codex",
        "gpt-6.3-astra",
        providers={
            "openai": {
                "models": {
                    "gpt-6.3-astra": {
                        "modalities": {"input": ["text", "image", "audio"]},
                        "limit": {"context": 272000, "output": 128000},
                    }
                }
            }
        },
    )
    assert resolved is not None
    assert resolved.input_modalities == ("text", "image", "audio")


@pytest.mark.asyncio
async def test_file_tool_imports_audio_artifact() -> None:
    captured: list[tuple[str, AttachmentKind]] = []

    class _FakeImport:
        async def import_source(self, path: str, kind: AttachmentKind) -> AttachmentRef:
            captured.append((path, kind))
            data = Path(path).read_bytes()
            return AttachmentRef(
                artifact_id="art-audio",
                kind=kind,
                filename=Path(path).name,
                media_type="audio/wav",
                size_bytes=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
            )

    class _FakeOp:
        async def execute(self, **arguments: Any) -> FileAudio:
            return FileAudio(text="[已读取音频文件 demo.wav]", mime_type="audio/wav", data=_wav_bytes())

        async def aclose(self) -> None:
            return None

    class _FakeFiles:
        def open(self, name: str, allowed_dir: Path | None = None) -> FileOperation:
            return cast(FileOperation, _FakeOp())

    class _FakeCtx:
        def require(self, key: Any) -> Any:
            if key is ARTIFACT_IMPORT:
                return _FakeImport()
            return _FakeFiles()

    files = cast(Files, _FakeFiles())
    tool = FileTool(cast(Context, _FakeCtx()), ReadFileTool(files))
    result = await tool.invoke("k1", {"path": "demo.wav"})
    assert result.outcome == "success"
    assert [(part.kind, part.value) for part in result.parts] == [
        ("text", "[已读取音频文件 demo.wav]"),
        ("artifact_ref", "art-audio"),
    ]
    assert len(captured) == 1 and captured[0][1] is AttachmentKind.FILE


@pytest.mark.asyncio
async def test_channel_artifact_store_adopts_webm_and_wav(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    # EBML header with DocType 'webm' placed past byte 12 (typical Matroska/WebM offset).
    webm_bytes = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\xf7\x81\x01\x42\x82\x84webm\x42\x87\x81\x02"
    webm_path = src_dir / "voice.webm"
    _ = webm_path.write_bytes(webm_bytes)

    meta = ArtifactStore(workspace / "ledger.sqlite3")
    try:
        store = ChannelAttachmentArtifactStore(workspace=workspace, metadata_store=meta)
        ref = await store.adopt_file(
            webm_path,
            allowed_root=src_dir,
            kind=AttachmentKind.FILE,
            filename="voice.webm",
            media_type="video/webm",
        )
        assert ref.kind is AttachmentKind.FILE
        assert ref.media_type == "audio/webm"
        loaded = await load_artifacts(
            store,
            [ref],
            accepts_images=False,
            accepts_audio=True,
            current_artifact_ids=frozenset({ref.artifact_id}),
        )
        assert loaded[ref.artifact_id][1] == {
            "type": "input_audio",
            "audio_url": "data:audio/webm;base64," + base64.b64encode(webm_bytes).decode("ascii"),
        }
    finally:
        meta.close()

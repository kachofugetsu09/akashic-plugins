"""生成不可变交互附件；工具与可选聊天展示各自拥有生命周期。"""
from __future__ import annotations

import asyncio
import base64
import mimetypes
import re
import shutil
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from hashlib import sha256
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent.plugin_composition import Context
from agent.plugin_composition.plugin_config import PLUGIN_CONFIG
from plugins.assets.contract import INSTALLED_ASSETS
from plugins.host_execution.contract import FILES, FileError
from plugins.ledger.contract import ARTIFACT_IMPORT, ArtifactImport, AttachmentKind, ContentPart, json_value
from plugins.tools.contract import TOOLS, CallSource, Result
from plugins.ui.contract import SETTINGS_SLOT, UI, UI_SLOTS, ModelSettings, PluginUiDefinition, PluginUiRpcInvalidRequest

from . import dashboard
from .contract import VISUAL_RENDERER, VisualRenderResult
from .preview import Preview, PreviewFailed, PreviewUnavailable

api_version = 3
name = "visuals"
version = "1.2.1"
desc = "生成可交互的多媒体图表、解释和表达页面，支持内联音频/图片/视频，作为 HTML 消息附件保存"
inject = (PLUGIN_CONFIG, TOOLS, ARTIFACT_IMPORT, INSTALLED_ASSETS)
workspace_roots = ("visuals",)

_LOSSLESS_AUDIO_EXTS = frozenset({".wav", ".flac", ".aiff", ".aif"})
_MAX_DOCUMENT_BYTES = 50_000_000  # 与 message-entry.ts 的附件读取上限一致。
_TRANSCODE_THRESHOLD_BYTES = 64 * 1024
_EXTRA_MIME_TYPES: dict[str, str] = {
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".svg": "image/svg+xml",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".woff2": "font/woff2",
    ".vtt": "text/vtt",
}


def _guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _EXTRA_MIME_TYPES:
        return _EXTRA_MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


async def _transcode_audio_to_mp3(data: bytes) -> bytes | None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
            "-vn", "-b:a", "64k", "-f", "mp3", "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return None
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(input=data), timeout=30.0)
    except TimeoutError:
        return None
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
    if proc.returncode != 0 or not stdout:
        return None
    return stdout


async def _read_media_bytes(ctx: Context | None, key: str, raw_path: str) -> tuple[bytes, str]:
    path = Path(raw_path)
    try:
        path = path.expanduser()
        if path.is_file():
            return await asyncio.to_thread(path.read_bytes), path.name
    except (OSError, RuntimeError) as error:
        if ctx is None:
            raise ValueError(f"media[{key!r}] 读取失败：{error}") from error
    if ctx is not None:
        with ctx.borrow(FILES) as files:
            if files is not None:
                async with files.bytes() as reader:
                    chunk = await reader.read(raw_path)
                    if isinstance(chunk, FileError):
                        raise ValueError(f"media[{key!r}] 读取失败：{chunk.text}")
                    size, version, filename = chunk.size, chunk.version, chunk.filename or path.name
                    buf = bytearray(chunk.data)
                    while len(buf) < size:
                        chunk = await reader.read(raw_path, offset=len(buf), version=version)
                        if isinstance(chunk, FileError):
                            raise ValueError(f"media[{key!r}] 读取失败：{chunk.text}")
                        if not chunk.data or chunk.version != version or chunk.size != size:
                            raise ValueError(f"media[{key!r}] 文件变化或读取不完整")
                        buf.extend(chunk.data)
                    if len(buf) != size:
                        raise ValueError(f"media[{key!r}] 文件大小不符")
                    return bytes(buf), filename
    raise ValueError(f"media[{key!r}] 指向的文件不存在：{raw_path}")


async def _encode_media_uri(ctx: Context | None, key: str, raw_path: str) -> str:
    data, filename = await _read_media_bytes(ctx, key, raw_path)
    name_path = Path(filename)
    if name_path.suffix.lower() in _LOSSLESS_AUDIO_EXTS and len(data) > _TRANSCODE_THRESHOLD_BYTES:
        compressed = await _transcode_audio_to_mp3(data)
        if compressed is not None:
            encoded = base64.b64encode(compressed).decode("ascii")
            return f"data:audio/mpeg;base64,{encoded}"
    mime = _guess_mime(name_path)
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{encoded}"


async def _inline_media(html: str, media: Mapping[str, str], ctx: Context | None = None) -> str:
    if not media:
        return html
    # 只读取被引用的文件。按出现顺序逐个编码，避免同时启动大量 ffmpeg。
    if "" in media:
        raise ValueError("media 别名不能为空")
    aliases = "|".join(map(re.escape, sorted(media, key=len, reverse=True)))
    pattern = re.compile(rf"\{{\{{media:({aliases})\}}\}}|media://({aliases})(?![\w.-])")
    uris: dict[str, str] = {}
    total = 0
    for match in pattern.finditer(html):
        key = match[1] or match[2]
        if key not in uris:
            uris[key] = await _encode_media_uri(ctx, key, media[key])
        total += len(uris[key])
        if total > _MAX_DOCUMENT_BYTES:
            raise ValueError("内联媒体超过 50 MB，请缩小文件或减少重复引用")
    return pattern.sub(lambda match: uris[match[1] or match[2]], html)


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    executable_path: str | None = None


class Visual(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str = Field(min_length=1, max_length=120, description="简短中文标题")
    summary: str = Field(min_length=1, max_length=2000, description="一两句话的结论，只在无法显示交互图时代替图出现；不要写成后文正文")
    # 写法随 visualize 技能按需读取，不常驻工具 schema。
    html: str = Field(min_length=1, max_length=2_000_000, description=(
        "完整 HTML body 片段，可含内联 style/script、SVG、Canvas 及音视频/图片等多媒体元素。"
        "引用 media 参数提供的本地文件时写 {{media:别名}} 或 media://别名，服务端会自动内联为 data URI。"
        "写法见 visualize 技能：数据图读 charts.md，示意图读 diagrams.md，交互讲解与卡片读 interactive.md。"
    ))
    media: dict[str, str] = Field(default_factory=dict, description=(
        "可选的本地多媒体文件映射（别名 -> 本地路径），支持音频（wav/mp3/ogg/m4a/flac 等）、图片、视频及任意文件。"
        "在 html 中用 {{media:别名}} 或 media://别名 引用；有 ffmpeg 时大体积无损音频会转为 MP3，否则内联原文件。"
    ))
    draft: bool = Field(default=False, description=(
        "true 时只渲染并回传截图，不发布给用户；看过截图、改好后再省略本参数正式发布。正式发布后用户就会看到这张图，再调用会多出一张。"
    ))


class VisualRendererService:
    """向其他插件提供的受控可视化预检与自包含文档装配服务。"""

    def __init__(self, preview: Preview, plugin_dir: Path, ctx: Context | None = None) -> None:
        self._preview = preview
        self._plugin_dir = plugin_dir
        self._ctx = ctx
        self._template = (plugin_dir / "frame.html").read_text(encoding="utf-8").replace(
            "/*visual-theme*/",
            "@layer ak-default{" + (plugin_dir / "preview-theme.css").read_text(encoding="utf-8") + "}",
        )

    def schema(self) -> dict[str, object]:
        return Visual.model_json_schema()

    def skill_dir(self) -> Path:
        return self._plugin_dir / "skills" / "visualize"

    def build_document(self, title: str, html: str) -> str:
        return self._template.replace("<title></title>", f"<title>{escape(title)}</title>", 1).replace(
            "<!--visual-content-->", html, 1,
        )

    async def render(
        self,
        *,
        title: str,
        summary: str,
        html: str,
        media: Mapping[str, str] | None = None,
        draft: bool = False,
        skip_preflight: bool = False,
    ) -> VisualRenderResult:
        try:
            payload: dict[str, object] = {"title": title, "summary": summary, "html": html, "draft": draft}
            if media:
                payload["media"] = dict(media)
            visual = Visual.model_validate(payload)
            inlined_html = await _inline_media(visual.html, visual.media, self._ctx)
        except (ValueError, OSError) as error:
            return VisualRenderResult(ok=False, title=title, summary=summary, error=str(error), draft=draft)
        document = self.build_document(visual.title, inlined_html)
        if len(document.encode("utf-8")) > _MAX_DOCUMENT_BYTES:
            return VisualRenderResult(ok=False, title=title, summary=summary, error="完整 HTML 附件超过 50 MB", draft=draft)
        screenshot = b""
        if not skip_preflight:
            try:
                screenshot = await self._preview.check(document)
            except (PreviewFailed, PreviewUnavailable) as error:
                return VisualRenderResult(
                    ok=False,
                    title=visual.title,
                    summary=visual.summary,
                    error=str(error),
                    draft=visual.draft,
                )
        return VisualRenderResult(
            ok=True,
            title=visual.title,
            summary=visual.summary,
            document=document,
            screenshot=screenshot,
            draft=visual.draft,
        )


class VisualTool:
    idempotent = False

    def __init__(self, renderer: VisualRendererService, artifacts: ArtifactImport, root: Path) -> None:
        self._renderer = renderer
        self._artifacts = artifacts
        self._root = root

    async def prepare(self, arguments: Mapping[str, object], source: CallSource | None = None) -> Mapping[str, object] | str:
        try:
            return Visual.model_validate(json_value(arguments)).model_dump()
        except ValidationError as error:
            return str(error)

    async def invoke(self, key: str, arguments: Mapping[str, object]) -> Result:
        """预检完成后保存自包含 HTML 文件并发布为附件；草稿只回传截图；失败沿普通工具结果返回模型。"""
        visual = Visual.model_validate(json_value(arguments))
        rendered = await self._renderer.render(
            title=visual.title, summary=visual.summary, html=visual.html, media=visual.media, draft=visual.draft,
        )
        if not rendered.ok:
            return Result("error", (ContentPart("text", rendered.error),))
        name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "-", visual.title).strip(" .")[:60] or "visual"
        stem = f"{name}-{sha256(key.encode()).hexdigest()[:8]}"
        # 1. 草稿不写文件也不交付附件：结果里只有截图，宿主把它留在调用卡片，用户界面不多出一张图。
        image = await self._import_screenshot(stem, rendered.screenshot)
        if visual.draft:
            return Result("success", (
                ContentPart("text", f"### 草稿：{visual.title}\n\n草稿没有展示给用户。附图是 720px 宽的渲染截图；"
                            "按 visualize 技能的清单检查，改好后省略 draft 正式发布同一张图。"),
                ContentPart("artifact_ref", image),
            ))
        # 2. 文件留在 workspace，模型可以把同一路径交给其他工具推送或分享。
        path = self._root / f"{stem}.html"
        await asyncio.to_thread(path.write_text, rendered.document, encoding="utf-8")
        artifact = await self._artifacts.import_source(str(path), AttachmentKind.FILE)
        return Result("success", (
            ContentPart("text", f"### {visual.title}\n\n{visual.summary}\n\nHTML 文件：{path}\n\n"
                        "交互图已显示给用户，正文不要复述图里已有的数字和标签，只补充图外的含义。"
                        "附图是 720px 宽的预检截图；不要为改善外观再次发布，否则用户会看到两张图。"),
            ContentPart("artifact_ref", artifact.artifact_id),
            ContentPart("artifact_ref", image),
        ))

    # 预检截图是给模型自检的观察；宿主把同一结果里的图片留在调用卡片，用户只看到交互图。
    async def _import_screenshot(self, stem: str, screenshot: bytes) -> str:
        with TemporaryDirectory(prefix="akashic-visual-") as directory:
            shot = Path(directory) / f"{stem}.png"
            await asyncio.to_thread(shot.write_bytes, screenshot)
            return (await self._artifacts.import_source(str(shot), AttachmentKind.IMAGE)).artifact_id

    async def query(self, key: str) -> Result | None:
        # 没有重放凭据时不重新发布；tools owner 负责保留已提交的结果。
        return None


# 插件自己声明的浏览器入口；资源缺失或损坏返回 None，由预检在用到时给出带修复办法的错误。
def _declared_browser(ctx: Context) -> str | None:
    try:
        return str(ctx.runtime.resource("chromium-headless-shell"))
    except (RuntimeError, AttributeError):  # CompositionError：未声明、缺失或损坏；AttributeError：Core 版本早于资源接口
        return None


async def apply(ctx: Context) -> None:
    """工具依赖附件导入；聊天 UI 可单独出现、卸载和重新出现。"""
    config = Config.model_validate(ctx.config)
    preview = Preview(config.executable_path, declared=lambda: _declared_browser(ctx))
    await ctx.provide(dashboard.SETTINGS, ModelSettings(ctx, Config, ("executable_path",)))
    await ctx.effect(lambda: preview.close, label="visual-preview")
    root = ctx.workspace_root("visuals")
    await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True)
    renderer = VisualRendererService(preview, Path(__file__).parent, ctx)
    await ctx.provide(VISUAL_RENDERER, renderer)
    tool = VisualTool(renderer, ctx.require(ARTIFACT_IMPORT), root)

    @asynccontextmanager
    async def open_tool(_state: Mapping[str, object]) -> AsyncIterator[VisualTool]:
        yield tool

    # 工具组按需解锁：visualize 技能说明什么时候画、怎么画，用到时再 load_tools。
    await ctx.require(INSTALLED_ASSETS).register(ctx, "skills", "skills")
    catalog = ctx.require(TOOLS)
    await catalog.declare_group(ctx, description=desc)
    await catalog.register(ctx, name="render_visual", description=(
        "在图表、关系或参数试验能帮助理解时，生成可交互附件。先读 visualize 技能，先解释直觉再调用；"
        "成功后可继续说明。" + desc),
                           parameters=Visual.model_json_schema(), open=open_tool, parallel=True,
                           icon="bar-chart-2", label="绘制图表")

    async def register_ui(child: Context) -> None:
        await child.require(UI).register(child, web="web_module.js", dashboard=lambda: dashboard,
                                         requires=("shell.settings-plugins.v1",), contract_digests=SETTINGS_SLOT,
                                         navigation_paths=("/visuals/frame.html",))

        def query(method: str, payload: dict[str, object], *, session_id: str | None, turn_id: str | None) -> object:
            raise PluginUiRpcInvalidRequest("可视化只读取消息附件，不提供 UI RPC")

        await child.require(UI_SLOTS).register_plugin_ui(child,
            PluginUiDefinition(module="message_ui.js", slots=("message.attachment",)), query=query)

    await ctx.inject((UI, UI_SLOTS, dashboard.SETTINGS), register_ui, name="visual-ui")

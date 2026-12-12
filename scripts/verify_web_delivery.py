"""通过正式目录和 ASGI 应用核对 Web 分块的交付与准入。"""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from plugins.ui.contract import WebModuleDescriptor
from plugins.ui.dashboard_app import create_dashboard_app
from plugins.ui.web import build_web_ui_catalog, encode_web_ui_bootstrap, resolve_web_module


async def verify_delivery() -> None:
    """从构建目录读取完整聊天包，走与浏览器相同的 HTTP 请求。"""
    asset = resolve_web_module(Path("plugins/conversation_ui"), "web_module.js")
    assert asset and asset.bundle
    bundle = asset.bundle
    catalog = build_web_ui_catalog((WebModuleDescriptor("conversation-ui", "install", "v1", asset),))
    bootstrap = json.loads(encode_web_ui_bootstrap(catalog, "snapshot"))
    module, = bootstrap["modules"]
    assert module["module"] is None and module["bundleSha256"] == bundle.digest
    app = create_dashboard_app(Path("plugins/ui/static/dashboard"), catalog=lambda: catalog)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        html = await client.get("/")
        assert html.status_code == 200 and html.headers["cache-control"] == "no-store"
        assert bundle.base + "web_module.js" in html.text
        assert f"style-{bundle.style_digest}.css" in html.text
        for suffix, mime in ((".js", "text/javascript"), (".css", "text/css"),
                             (".mjs", "text/javascript"), (".woff2", "font/woff2")):
            name = max((n for n in bundle.files if n.endswith(suffix)), key=lambda n: len(bundle.files[n]))
            for encoding in ("identity", "gzip"):
                result = await client.get(bundle.base + name, headers={"Accept-Encoding": encoding})
                assert result.status_code == 200 and result.content == bundle.files[name]
                assert result.headers["content-type"].split(";")[0] == mime
                assert result.headers["vary"] == "Accept-Encoding"
                assert "private" in result.headers["cache-control"] and "immutable" in result.headers["cache-control"]
                compressed = encoding == "gzip" and suffix != ".woff2"
                assert result.headers.get("content-encoding") == ("gzip" if compressed else None)
        for url in (bundle.base + "unknown.js", bundle.base + "static/web/%2e%2e/web_module.js",
                    "/dashboard/modules/" + "0" * 64 + "/web_module.js"):
            response = await client.get(url)
            assert response.status_code == 404 and response.headers["cache-control"] == "no-store"


def verify_admission(root: Path) -> None:
    """同一份第三方模块可不带样式，但不能携带跨包引用。"""
    chunks = root / "static/web"
    chunks.mkdir(parents=True)
    (root / "web_module.json").write_text('{"kind":"bundle"}')
    (root / "web_module.js").write_text("export function activate(ctx) { return () => {}; }")
    asset = resolve_web_module(root, "web_module.js")
    assert asset and asset.bundle and asset.bundle.style_digest is None
    for name, source, message in (
        ("lazy.css", '@import "other.css";', "不能导入"),
        ("lazy.css", r'@\69mport "other.css";', "不能导入"),
        ("style.css", "a{background:url(https://example.org/a.svg)}", "引用越界"),
        ("chunk.js", 'import "../other.js"', "导入越界"),
        ("escape.js", None, "分块无效"),
    ):
        path = chunks / name
        if source is None:
            path.symlink_to(root / "web_module.js")
        else:
            path.write_text(source)
        try:
            resolve_web_module(root, "web_module.js")
        except RuntimeError as error:
            assert message in str(error), error
        else:
            raise AssertionError(f"未拒绝 {name}")
        path.unlink()


if __name__ == "__main__":
    asyncio.run(verify_delivery())
    with TemporaryDirectory() as directory:
        verify_admission(Path(directory))
    print("Web 分块准入、目录、预加载、MIME、压缩与缓存检查通过")

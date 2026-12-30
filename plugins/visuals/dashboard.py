"""提供设置和交互文档的静态入口，不读取附件或业务状态。"""
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from agent.plugin_composition import DashboardContext, ServiceKey
from plugins.ui.contract import UI, Configuration

SETTINGS = ServiceKey[Configuration]("visuals.settings.v1")
inject = (UI, SETTINGS)


def register(app: FastAPI, context: DashboardContext) -> None:
    context.require(UI).register_configuration(app, context, SETTINGS, "/api/dashboard/visuals/config")
    register_frame(app, context)


def register_frame(app: FastAPI, context: DashboardContext) -> None:
    """由插件 UI 生命周期发布静态入口，允许自由执行脚本与多媒体播放。"""
    document = (context.plugin_dir / "bootstrap.html").read_text(encoding="utf-8")

    @app.get("/visuals/frame.html")
    async def frame() -> HTMLResponse:
        return HTMLResponse(document, headers={
            "Cache-Control": "no-cache",
            "Content-Security-Policy": (
                "default-src * data: blob: 'unsafe-inline' 'unsafe-eval'; "
                "script-src * data: blob: 'unsafe-inline' 'unsafe-eval'; "
                "style-src * data: blob: 'unsafe-inline'; "
                "img-src * data: blob:; "
                "media-src * data: blob:; "
                "font-src * data: blob:; "
                "connect-src * data: blob:; "
                "frame-src * data: blob:; "
                "frame-ancestors 'self'"
            ),
        })

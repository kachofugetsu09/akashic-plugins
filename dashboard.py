"""weixin_channel Dashboard 路由：托管标准配置接口与微信扫码登录接口。"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict

from agent.plugin_composition import DashboardContext
from plugins.ui.contract import UI

from .settings import QR_LOGIN, SETTINGS

inject = (UI, SETTINGS, QR_LOGIN)


class QrPollBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str
    verify_code: str = ""


def register(app: FastAPI, context: DashboardContext) -> None:
    context.require(UI).register_configuration(
        app,
        context,
        SETTINGS,
        "/api/dashboard/weixin_channel/config",
    )

    @app.post("/api/dashboard/weixin_channel/qr/start")
    async def qr_start() -> dict[str, object]:
        try:
            return await context.require(QR_LOGIN).start()
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        except RuntimeError as error:
            raise HTTPException(status_code=502, detail=str(error)) from None

    @app.post("/api/dashboard/weixin_channel/qr/poll")
    async def qr_poll(body: QrPollBody) -> dict[str, object]:
        try:
            return await context.require(QR_LOGIN).poll(
                session_id=body.session_id,
                verify_code=body.verify_code,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        except RuntimeError as error:
            raise HTTPException(status_code=502, detail=str(error)) from None

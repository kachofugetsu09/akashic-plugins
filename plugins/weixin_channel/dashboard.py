"""weixin_channel Dashboard 路由：托管标准配置接口与微信扫码登录接口。"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict

from agent.plugin_composition import DashboardContext
from plugins.ui.contract import UI

from .settings import QR_LOGIN, SETTINGS

inject = (UI, SETTINGS, QR_LOGIN)


class QrStartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: str = ""


class QrPollBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    qr_code: str
    poll_host: str = ""
    verify_code: str = ""
    base_url: str = ""


def register(app: FastAPI, context: DashboardContext) -> None:
    context.require(UI).register_configuration(
        app,
        context,
        SETTINGS,
        "/api/dashboard/weixin_channel/config",
    )

    @app.post("/api/dashboard/weixin_channel/qr/start")
    async def qr_start(body: QrStartBody | None = None) -> dict[str, object]:
        payload = body or QrStartBody()
        try:
            return await context.require(QR_LOGIN).start(base_url=payload.base_url)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        except RuntimeError as error:
            raise HTTPException(status_code=502, detail=str(error)) from None

    @app.post("/api/dashboard/weixin_channel/qr/poll")
    async def qr_poll(body: QrPollBody) -> dict[str, object]:
        try:
            return await context.require(QR_LOGIN).poll(
                qr_code=body.qr_code,
                poll_host=body.poll_host,
                verify_code=body.verify_code,
                base_url=body.base_url,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        except RuntimeError as error:
            raise HTTPException(status_code=502, detail=str(error)) from None

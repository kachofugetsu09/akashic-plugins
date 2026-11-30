"""QQ 官方机器人（开放平台 OpenAPI + WebSocket）渠道配置模型。"""

from __future__ import annotations

from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent.plugin_composition import CredentialRef

DEFAULT_API_BASE = "https://api.sgroup.qq.com"
DEFAULT_TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"


def validate_http_url(value: str, field_name: str) -> str:
    """校验无凭据的 HTTP(S) URL。"""
    cleaned = value.strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"{field_name} 必须是无凭据的 HTTP(S) URL")
    return cleaned


class QQChannelConfig(BaseModel):
    """校验固定输入中的 QQ 官方机器人配置与凭据引用。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool | None = False
    app_id: str = ""
    client_secret: CredentialRef | None = None
    api_base: str = DEFAULT_API_BASE
    token_url: str = DEFAULT_TOKEN_URL
    markdown_support: bool = False
    enable_input_hint: bool = True
    enable_streaming: bool = False
    allow_from: tuple[str, ...] = ()
    timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def check_config(self) -> QQChannelConfig:
        validate_http_url(self.api_base, "api_base")
        validate_http_url(self.token_url, "token_url")
        if self.enabled:
            if not self.app_id.strip():
                raise ValueError("启用 QQ 官方机器人需要填写 App ID")
            if self.client_secret is None:
                raise ValueError("启用 QQ 官方机器人需要填写 Client Secret")
        return self

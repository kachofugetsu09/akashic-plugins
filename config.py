from __future__ import annotations

from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent.plugin_composition import CredentialRef


class TelegramChannelConfig(BaseModel):
    """校验固定输入中的 Telegram 配置和凭据引用。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool | None = False
    token: CredentialRef | None = None
    allow_from: tuple[str, ...] = ()
    api_base: str = "https://api.telegram.org"
    timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    stream_enabled: bool = True
    show_tool_calls: bool = True
    group_require_mention: bool = True
    media_group_window_ms: int = Field(default=700, ge=0, le=5000)

    @model_validator(mode="after")
    def check_enabled_credentials(self) -> TelegramChannelConfig:
        url = urlsplit(self.api_base)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("api_base 必须是无凭据的 HTTP(S) URL")
        if self.enabled and self.token is None:
            raise ValueError("启用 Telegram channel 需要 token")
        return self

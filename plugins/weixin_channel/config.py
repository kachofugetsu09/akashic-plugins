"""微信个人号（iLink ClawBot）渠道配置模型。"""

from __future__ import annotations

from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent.plugin_composition import CredentialRef

DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
DEFAULT_CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
DEFAULT_BOT_TYPE = "3"


def validate_http_base_url(value: str, field_name: str) -> str:
    """校验无凭据、无查询串的 HTTP(S) 基础地址。"""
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


class WeixinChannelConfig(BaseModel):
    """校验固定输入中的微信 iLink 配置与凭据引用。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool | None = False
    token: CredentialRef | None = None
    base_url: str = DEFAULT_BASE_URL
    cdn_base_url: str = DEFAULT_CDN_BASE_URL
    poll_timeout_seconds: int = Field(default=35, ge=5, le=120)
    enable_typing: bool = True
    allow_from: tuple[str, ...] = ()

    @model_validator(mode="after")
    def check_config(self) -> WeixinChannelConfig:
        validate_http_base_url(self.base_url, "base_url")
        validate_http_base_url(self.cdn_base_url, "cdn_base_url")
        if self.enabled and self.token is None:
            raise ValueError("启用微信接入需要先完成扫码绑定或填写 iLink Token")
        return self

"""助手身份与表达偏好的只读合同。"""
from __future__ import annotations

from typing import Protocol

from agent.plugin_composition import ServiceKey

DEFAULT_ASSISTANT_NAME = "Akashic"


class AssistantIdentity(Protocol):
    def name(self) -> str: ...

    def expose_on_login(self) -> bool: ...

    def work_commentary(self) -> bool: ...


ASSISTANT_IDENTITY = ServiceKey[AssistantIdentity]("assistant_identity.v1")

"""Herdr 插件公共契约：向外暴露多机器编排服务键。"""
from __future__ import annotations

from agent.plugin_composition import ServiceKey

from .service import HerdrService

HERDR_SERVICE = ServiceKey[HerdrService]("herdr.service.v1")

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any, TypeVar, cast

from agent.plugin_composition.context import Context
from agent.plugin_composition.model import CallerIdentity, ServiceKey
from core.common.frozen_json import freeze_json
from .log import MessageLog

_T = TypeVar("_T")


class Bindings:
    """保存业务选择与来源证据；打开当前 provider，由它校验业务兼容性。"""

    def __init__(self, log: MessageLog, context: Context):
        self._log = log
        self._context = context
        # 只有当前账本已确认、且调用方再次给出同一份冻结对象的选择才可命中。
        self._confirmed: dict[int, tuple[object, str, tuple[CallerIdentity, ...], str]] = {}

    def bind(
        self,
        service: ServiceKey[Any],
        metadata: Mapping[str, object],
        *,
        contributors: tuple[Context, ...] = (),
    ) -> str:
        """从当前许可保存业务选择与来源身份，不保存代码或依赖快照。"""
        log = self._log
        origins = self._context.service_origins(service, contributors=contributors)
        if not origins:
            raise ValueError("Core 服务绑定需要实际目标注册 owner")
        # service_origins 每次重新核对许可及动态贡献者，不能只看工具注册代次。
        frozen = freeze_json(metadata)
        if frozen is metadata:
            saved = self._confirmed.get(id(frozen))
            if saved is not None and saved[0] is frozen and saved[1] == service.name and saved[2] == origins:
                return saved[3]
        descriptor = cast(Mapping[str, object], freeze_json({
            "version": 2,
            "origins": {item.plugin_id: item.generation_id for item in origins},
            "service": service.name,
            "metadata": frozen,
        }))
        payload = json.dumps(
            descriptor,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        identity = hashlib.sha256(payload.encode()).hexdigest()
        # 首次落盘沿用历史空格格式；摘要始终使用紧凑编码。
        log.save_binding(identity, descriptor)
        if frozen is metadata:
            if len(self._confirmed) >= 512:
                self._confirmed.clear()
            self._confirmed[id(frozen)] = (frozen, service.name, origins, identity)
        return identity

    def describe(self, identity: str, service: ServiceKey[Any]) -> Mapping[str, object]:
        """只读绑定的业务选择；展示或请求投影无需启动历史目标。"""
        return cast(Mapping[str, object], self._read_descriptor(identity, service)["metadata"])

    @asynccontextmanager
    async def open(
        self, identity: str, service: ServiceKey[_T]
    ) -> AsyncIterator[tuple[_T, Mapping[str, object]]]:
        """在当前 Root 打开真实 provider；业务兼容性由该服务的 open 检查。"""
        metadata = self.describe(identity, service)
        async with self._context.open_service(service) as value:
            yield cast(_T, value), cast(Mapping[str, object], metadata)

    def _read_descriptor(
        self, identity: str, service: ServiceKey[Any]
    ) -> Mapping[str, object]:
        """读取并校验 binding descriptor 的共同结构。"""
        descriptor = self._log.read_binding(identity)
        if descriptor["version"] not in {1, 2}:
            raise ValueError("binding 版本或服务不匹配")
        # 历史名称由合同 owner 声明；只读原事实，不注册别名或改写 descriptor。
        if descriptor["service"] not in (service.name, *service.binding_names):
            raise ValueError("binding 版本或服务不匹配")
        metadata = descriptor["metadata"]
        if not isinstance(metadata, Mapping):
            raise ValueError("binding metadata 必须是对象")
        return descriptor


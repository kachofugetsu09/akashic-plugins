"""多机器 Herdr 注册表：持久化在插件 data_root/machines.json，默认内置本机节点。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .protocol import HerdrError, MachineConfig

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_SSH_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:\-\[\]]{0,127}$")
_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def default_local_machine(session: str = "default", socket_path: str = "", herdr_bin: str = "") -> MachineConfig:
    return MachineConfig(
        id="local",
        label="本机",
        transport="local",
        session=session or "default",
        socket_path=socket_path,
        herdr_bin=herdr_bin,
    )


class MachineRegistry:
    """管理本机与远端 SSH 机器配置；本机节点始终保留不可删除。"""

    def __init__(self, data_root: Path, local_defaults: MachineConfig | None = None) -> None:
        self._file = data_root / "machines.json"
        self._local_defaults = local_defaults or default_local_machine()
        self._machines: dict[str, MachineConfig] = {}
        self.load()

    def load(self) -> None:
        items: dict[str, MachineConfig] = {"local": self._local_defaults}
        if self._file.is_file():
            try:
                raw = json.loads(self._file.read_text(encoding="utf-8"))
                for row in raw if isinstance(raw, list) else []:
                    try:
                        cfg = self._parse_row(row, allow_privileged=True)
                    except HerdrError:
                        cfg = None
                    if cfg:
                        items[cfg.id] = cfg
            except (OSError, json.JSONDecodeError):
                pass
        self._machines = items

    def _parse_row(self, row: Any, *, allow_privileged: bool = False) -> MachineConfig | None:
        if not isinstance(row, dict):
            return None
        mid = str(row.get("id") or "").strip().lower()
        if not _ID_RE.match(mid):
            return None
        transport = "local" if mid == "local" else "ssh"
        if mid != "local" and row.get("transport") not in (None, "", "ssh"):
            raise HerdrError("bad_request", "仅本机节点 local 允许使用 local transport")
        ssh_target = "" if transport == "local" else str(row.get("ssh_target") or "").strip()
        if transport == "ssh" and ssh_target and not _SSH_TARGET_RE.match(ssh_target):
            raise HerdrError("bad_request", "无效的 ssh_target：仅允许主机别名或 user@host，禁止选项前缀与空白字符")
        session = str(row.get("session") or "default").strip() or "default"
        if not _SESSION_RE.match(session):
            raise HerdrError("bad_request", "无效的 Herdr 会话名")
        existing = self._machines.get(mid)
        if allow_privileged:
            socket_path = str(row.get("socket_path") or "").strip()
            herdr_bin = str(row.get("herdr_bin") or "").strip()
        elif mid == "local":
            socket_path = existing.socket_path if existing else self._local_defaults.socket_path
            herdr_bin = existing.herdr_bin if existing else self._local_defaults.herdr_bin
        else:
            socket_path = ""
            herdr_bin = ""
        return MachineConfig(
            id=mid,
            label=str(row.get("label") or mid).strip()[:48],
            transport=transport,
            ssh_target=ssh_target,
            session=session,
            socket_path=socket_path,
            herdr_bin=herdr_bin,
        )

    def _save(self, machines: dict[str, MachineConfig]) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        payload = [
            {
                "id": m.id,
                "label": m.label,
                "transport": m.transport,
                "ssh_target": m.ssh_target,
                "session": m.session,
                "socket_path": m.socket_path,
                "herdr_bin": m.herdr_bin,
            }
            for m in machines.values()
        ]
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._file)

    def list(self) -> list[MachineConfig]:
        return list(self._machines.values())

    def get(self, machine_id: str) -> MachineConfig | None:
        return self._machines.get(machine_id)

    def upsert(self, row: dict[str, Any]) -> MachineConfig:
        cfg = self._parse_row(row, allow_privileged=False)
        if not cfg:
            raise HerdrError("bad_request", "机器 ID 需为小写字母/数字/短横线")
        if cfg.transport == "ssh" and not cfg.ssh_target:
            raise HerdrError("bad_request", "SSH 远端机器必须填写 ssh_target（如 hua-home 或 user@host）")
        next_machines = dict(self._machines)
        next_machines[cfg.id] = cfg
        self._save(next_machines)
        self._machines = next_machines
        return cfg

    def remove(self, machine_id: str) -> None:
        if machine_id == "local":
            raise HerdrError("forbidden", "本机节点不可删除")
        if machine_id not in self._machines:
            raise HerdrError("not_found", f"未找到机器: {machine_id}")
        next_machines = dict(self._machines)
        del next_machines[machine_id]
        self._save(next_machines)
        self._machines = next_machines

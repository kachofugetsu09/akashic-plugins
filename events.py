"""Phone 端侧通用事件流存储、声明式订阅规则与 Watch / UserInformation 适配。"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

AdapterKind = Literal["notification", "foreground", "appops", "media", "device"]
QueryAdapter = AdapterKind | Literal["interaction"]
DeliveryKind = Literal["realtime", "batch"]
RedactKind = Literal["full", "summary", "metadata_only"]

DEFAULT_TIMEZONE = "Asia/Shanghai"
_MAX_QUERY_LIMIT = 100
INTERACTION_DAYS = 30


class RuleMatchConfig(BaseModel):
    model_config = ConfigDict(extra="allow", strict=False)
    title_regex: str | None = None
    text_regex: str | None = None
    ignore_ongoing: bool = True
    ops: list[str] | None = None
    min_duration_s: int = Field(default=0, ge=0, le=86_400)


class RuleActionsConfig(BaseModel):
    model_config = ConfigDict(extra="allow", strict=False)
    auto_cancel: bool = False
    redact: RedactKind = "full"
    emit_watch: bool = Field(
        default=True,
        description="是否由该规则直接推送 Watch（保留用于兼容与 shell-health 等保活兜底；推荐设 false 并改由 phone_pipeline 的 watch_event Adapter 统一过滤投递）。",
    )
    watch_source: str | None = None
    watch_state: bool = False
    cooldown_s: int = Field(default=0, ge=0, le=86_400)
    delivery: DeliveryKind = "batch"
    inspect_on_exit: bool = False


class PhoneSubscriptionRule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=False)
    id: str = Field(min_length=1, max_length=100)
    enabled: bool = True
    adapter: AdapterKind
    package: str | None = Field(
        default="*",
        max_length=512,
        description="目标包名：'*' 通配、逗号分隔白名单，或使用 '!pkg' 排除",
    )
    exclude_packages: list[str] = Field(
        default_factory=list,
        max_length=64,
        description="黑名单包名列表；优先级高于 package 白名单与通配",
    )
    match: RuleMatchConfig = Field(default_factory=RuleMatchConfig)
    actions: RuleActionsConfig = Field(default_factory=RuleActionsConfig)
    expires_at: float | None = Field(default=None, ge=0)

    @field_validator("exclude_packages")
    @classmethod
    def _clean_exclude_packages(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in value:
            pkg = item.strip()
            if not pkg:
                continue
            if len(pkg) > 256:
                raise ValueError("exclude_packages 单项包名长度不能超过 256")
            if pkg not in seen:
                seen.add(pkg)
                cleaned.append(pkg)
        return cleaned

    def matches_package(self, package_name: str) -> bool:
        excludes = set(self.exclude_packages)
        raw = (self.package or "*").strip()
        includes: set[str] = set()
        wildcard = raw in ("", "*")
        if not wildcard:
            for part in raw.split(","):
                tok = part.strip()
                if not tok:
                    continue
                if tok == "*":
                    wildcard = True
                elif tok.startswith("!"):
                    neg = tok[1:].strip()
                    if neg:
                        excludes.add(neg)
                else:
                    includes.add(tok)
            if not includes:
                wildcard = True
        if package_name in excludes:
            return False
        return wildcard or package_name in includes

    def to_wire(self) -> dict[str, object]:
        return self.model_dump(mode="json")


def default_rules() -> list[PhoneSubscriptionRule]:
    return [
        PhoneSubscriptionRule(
            id="wechat-notifications",
            enabled=True,
            adapter="notification",
            package="com.tencent.mm",
            match=RuleMatchConfig(ignore_ongoing=True),
            actions=RuleActionsConfig(
                auto_cancel=True,
                redact="full",
                emit_watch=True,
                watch_source="phone.wechat",
                watch_state=False,
                cooldown_s=0,
                delivery="realtime",
            ),
        ),
        PhoneSubscriptionRule(
            id="app-sessions",
            enabled=True,
            adapter="foreground",
            package="*",
            match=RuleMatchConfig(min_duration_s=15),
            actions=RuleActionsConfig(
                redact="full",
                emit_watch=True,
                watch_source="phone.app",
                watch_state=False,
                cooldown_s=0,
                delivery="batch",
            ),
        ),
        PhoneSubscriptionRule(
            id="appops-sensors",
            enabled=True,
            adapter="appops",
            package="*",
            exclude_packages=["com.google.android.as"],
            match=RuleMatchConfig(ops=["FINE_LOCATION", "CAMERA", "RECORD_AUDIO"]),
            actions=RuleActionsConfig(
                redact="full",
                emit_watch=True,
                watch_source="phone.appops",
                watch_state=False,
                cooldown_s=120,
                delivery="batch",
            ),
        ),
        PhoneSubscriptionRule(
            id="media-playback",
            enabled=True,
            adapter="media",
            package="*",
            match=RuleMatchConfig(),
            actions=RuleActionsConfig(
                redact="full",
                emit_watch=True,
                watch_source="phone.media",
                watch_state=True,
                cooldown_s=5,
                delivery="batch",
            ),
        ),
        PhoneSubscriptionRule(
            id="device-context",
            enabled=True,
            adapter="device",
            package=None,
            match=RuleMatchConfig(),
            actions=RuleActionsConfig(
                redact="full",
                emit_watch=True,
                watch_source="phone.device",
                watch_state=True,
                cooldown_s=5,
                delivery="batch",
            ),
        ),
    ]


@dataclass(frozen=True, slots=True)
class StoredPhoneEvent:
    device_id: str
    event_id: str
    ts_ms: int
    adapter: str
    event_type: str
    rule_id: str
    package_name: str
    title: str
    summary: str
    payload: dict[str, object]


class RecentEventsParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    adapter: QueryAdapter | None = None
    package_name: str | None = Field(default=None, min_length=1, max_length=256)
    device_id: str | None = Field(default=None, min_length=1, max_length=128)
    since_hours: float = Field(default=24.0, gt=0, le=720.0)
    limit: int = Field(default=50, ge=1, le=_MAX_QUERY_LIMIT)


class AppSessionsParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    package_name: str | None = Field(default=None, min_length=1, max_length=256)
    device_id: str | None = Field(default=None, min_length=1, max_length=128)
    since_hours: float = Field(default=24.0, gt=0, le=720.0)
    limit: int = Field(default=50, ge=1, le=_MAX_QUERY_LIMIT)


class CurrentStateParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    device_id: str | None = Field(default=None, min_length=1, max_length=128)
    stale_after_seconds: int = Field(default=1800, ge=30, le=86_400)


class EmptyParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class InteractionDigestParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    package_name: str | None = Field(default=None, min_length=1, max_length=256)
    device_id: str | None = Field(default=None, min_length=1, max_length=128)
    since_hours: float = Field(default=6.0, gt=0, le=168.0)
    view_adapter: str = Field(default="builtin.session_digest", min_length=2, max_length=64)
    before_ts_ms: int | None = Field(default=None, ge=1)
    before_id: int | None = Field(default=None, ge=1)


class CuratedEventsParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    view_id: str = Field(default="filtered", min_length=2, max_length=64)
    adapter: QueryAdapter | None = None
    package_name: str | None = Field(default=None, min_length=1, max_length=256)
    device_id: str | None = Field(default=None, min_length=1, max_length=128)
    since_hours: float = Field(default=24.0, gt=0, le=720.0)
    limit: int = Field(default=50, ge=1, le=_MAX_QUERY_LIMIT)
    auto_materialize: bool = False


class PhoneEventStore:
    """持久化手机端侧订阅规则与多适配器事件流（SQLite + 原子 rules.json）。"""

    def __init__(self, data_root: Path, *, timezone: str = DEFAULT_TIMEZONE) -> None:
        self.data_root = Path(data_root)
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.tz = ZoneInfo(timezone)
        self._db_path = self.data_root / "events.sqlite3"
        self._rules_path = self.data_root / "rules.json"
        self._init_db()
        self._ensure_rules_file()
        self._next_sweep = 0.0
        self._expire_interactions()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    ts_ms INTEGER NOT NULL,
                    adapter TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    package_name TEXT NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    received_at_ms INTEGER NOT NULL,
                    UNIQUE(device_id, event_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts_ms DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_adapter_ts ON events(adapter, ts_ms DESC)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS device_state (
                    device_id TEXT NOT NULL,
                    slot TEXT NOT NULL,
                    ts_ms INTEGER NOT NULL,
                    package_name TEXT NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at_ms INTEGER NOT NULL,
                    PRIMARY KEY(device_id, slot)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS curated_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    view_id TEXT NOT NULL,
                    item_key TEXT NOT NULL,
                    output_kind TEXT NOT NULL,
                    device_id TEXT NOT NULL DEFAULT '',
                    ts_ms INTEGER NOT NULL,
                    end_ts_ms INTEGER NOT NULL,
                    package_name TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    source_start_id INTEGER NOT NULL,
                    source_end_id INTEGER NOT NULL,
                    source_ids_json TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at_ms INTEGER NOT NULL,
                    UNIQUE(view_id, item_key)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_curated_view_ts ON curated_events(view_id, ts_ms DESC, id DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_curated_view_src ON curated_events(view_id, source_end_id DESC)"
            )
            _ = conn.execute(
                "CREATE TABLE IF NOT EXISTS watch_delivery (adapter TEXT PRIMARY KEY, last_raw_id INTEGER NOT NULL)"
            )
            _ = conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pipeline_watermarks (
                    view_id TEXT PRIMARY KEY,
                    last_raw_id INTEGER NOT NULL,
                    pipeline_hash TEXT NOT NULL,
                    raw_count INTEGER NOT NULL DEFAULT 0,
                    stored_count INTEGER NOT NULL DEFAULT 0,
                    updated_at_ms INTEGER NOT NULL
                )
                """
            )

    def _expire_interactions(self) -> None:
        # No periodic wake-up. Only v2 records are subject to this policy.
        now = time.time()
        if now < self._next_sweep:
            return
        cutoff_ms = int((now - INTERACTION_DAYS * 86400) * 1000)
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM events WHERE adapter='interaction' AND event_id GLOB 'ui2:*' AND received_at_ms <= ?",
                (cutoff_ms,),
            )
            conn.execute(
                "DELETE FROM curated_events WHERE created_at_ms <= ?",
                (cutoff_ms,),
            )
        self._next_sweep = now + 3600

    def _ensure_rules_file(self) -> None:
        if self._rules_path.exists():
            return
        self._write_rules_state(1, default_rules())

    def _read_rules_state(self) -> tuple[int, list[PhoneSubscriptionRule]]:
        if not self._rules_path.exists():
            rules = default_rules()
            self._write_rules_state(1, rules)
            return 1, rules
        raw = json.loads(self._rules_path.read_text(encoding="utf-8"))
        version = int(raw.get("rules_version") or 1)
        rules: list[PhoneSubscriptionRule] = []
        for item in raw.get("rules") or []:
            try:
                rules.append(PhoneSubscriptionRule.model_validate(item))
            except ValidationError:
                continue
        return version, rules

    def _write_rules_state(self, version: int, rules: list[PhoneSubscriptionRule]) -> None:
        payload = {
            "rules_version": version,
            "updated_at": datetime.now(UTC).isoformat(),
            "rules": [rule.to_wire() for rule in rules],
        }
        tmp = self._rules_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self._rules_path)

    def get_rules_payload(self, *, now: float | None = None) -> dict[str, object]:
        now_s = time.time() if now is None else now
        version, rules = self._read_rules_state()
        active = [
            rule.to_wire()
            for rule in rules
            if rule.expires_at is None or rule.expires_at > now_s
        ]
        return {"rules_version": version, "rules": active}

    def purge_events(
        self,
        *,
        package_name: str | None = None,
        adapter: QueryAdapter | None = None,
    ) -> int:
        clauses: list[str] = []
        args: list[object] = []
        if package_name:
            clauses.append("package_name = ?")
            args.append(package_name)
        if adapter:
            clauses.append("adapter = ?")
            args.append(adapter)
        if not clauses:
            raise ValueError("purge_events 必须至少指定 package_name 或 adapter")
        sql = f"DELETE FROM events WHERE {' AND '.join(clauses)}"
        with self._connect() as conn:
            cur = conn.execute(sql, args)
            conn.commit()
            return int(cur.rowcount or 0)

    def list_rules(self, *, include_expired: bool = False) -> dict[str, object]:
        now_s = time.time()
        version, rules = self._read_rules_state()
        items = [
            rule.to_wire()
            for rule in rules
            if include_expired or rule.expires_at is None or rule.expires_at > now_s
        ]
        return {"rules_version": version, "rules": items}

    def upsert_rule(self, rule: PhoneSubscriptionRule) -> dict[str, object]:
        version, rules = self._read_rules_state()
        now_s = time.time()
        kept = [
            existing for existing in rules
            if existing.id != rule.id and (existing.expires_at is None or existing.expires_at > now_s)
        ]
        kept.append(rule)
        new_version = version + 1
        self._write_rules_state(new_version, kept)
        return self.get_rules_payload(now=now_s)

    def remove_rule(self, rule_id: str) -> tuple[bool, dict[str, object]]:
        version, rules = self._read_rules_state()
        kept = [existing for existing in rules if existing.id != rule_id]
        if len(kept) == len(rules):
            return False, self.get_rules_payload()
        self._write_rules_state(version + 1, kept)
        return True, self.get_rules_payload()

    def set_rule_enabled(self, rule_id: str, enabled: bool) -> tuple[bool, dict[str, object]]:
        version, rules = self._read_rules_state()
        found = False
        updated: list[PhoneSubscriptionRule] = []
        for existing in rules:
            if existing.id == rule_id:
                found = True
                updated.append(existing.model_copy(update={"enabled": enabled}))
            else:
                updated.append(existing)
        if not found:
            return False, self.get_rules_payload()
        self._write_rules_state(version + 1, updated)
        return True, self.get_rules_payload()

    def find_rule(self, rule_id: str) -> PhoneSubscriptionRule | None:
        _, rules = self._read_rules_state()
        for rule in rules:
            if rule.id == rule_id:
                return rule
        return None

    def ingest_events(
        self,
        device_id: str,
        raw_events: list[Mapping[str, object]],
        *, receipts: dict[str, str] | None = None,
    ) -> list[StoredPhoneEvent]:
        self._expire_interactions()
        if not raw_events:
            return []
        now_ms = int(time.time() * 1000)
        accepted: list[StoredPhoneEvent] = []
        with self._connect() as conn:
            for item in raw_events:
                event_id = str(item.get("event_id") or "").strip()[:128]
                adapter = str(item.get("adapter") or "").strip()[:40]
                if not event_id or not adapter:
                    continue
                raw_ts = item.get("ts_ms")
                ts_ms = int(raw_ts) if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) else now_ms
                event_type = str(item.get("event_type") or adapter).strip()[:64]
                rule_id = str(item.get("rule_id") or "").strip()[:100]
                package_name = str(item.get("package_name") or "").strip()[:256]
                title = str(item.get("title") or "").strip()[:500]
                summary = str(item.get("summary") or item.get("text") or "").strip()[:2000]
                raw_payload = item.get("payload")
                payload_dict = (
                    {str(k): v for k, v in cast(Mapping[str, object], raw_payload).items()}
                    if isinstance(raw_payload, Mapping)
                    else {}
                )
                payload_json = json.dumps(payload_dict, ensure_ascii=False, separators=(",", ":"))
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO events (
                        device_id, event_id, ts_ms, adapter, event_type,
                        rule_id, package_name, title, summary, payload_json, received_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        device_id, event_id, ts_ms, adapter, event_type,
                        rule_id, package_name, title, summary, payload_json, now_ms,
                    ),
                )
                if receipts is not None and adapter == "interaction" and event_id not in receipts:
                    if cur.rowcount > 0:
                        receipts[event_id] = "stored"
                    else:
                        previous = conn.execute(
                            "SELECT adapter, package_name, event_type, ts_ms, payload_json FROM events WHERE device_id=? AND event_id=?",
                            (device_id, event_id),
                        ).fetchone()
                        same = (
                            previous is not None
                            and tuple(previous)[:3] == (adapter, package_name, event_type)
                            and (raw_ts is None or previous["ts_ms"] == ts_ms)
                            and json.loads(previous["payload_json"]) == payload_dict
                        )
                        receipts[event_id] = "duplicate" if same else "conflict"
                if cur.rowcount > 0:
                    accepted.append(
                        StoredPhoneEvent(
                            device_id=device_id,
                            event_id=event_id,
                            ts_ms=ts_ms,
                            adapter=adapter,
                            event_type=event_type,
                            rule_id=rule_id,
                            package_name=package_name,
                            title=title,
                            summary=summary,
                            payload=payload_dict,
                        )
                    )
                if adapter in ("foreground", "media", "device"):
                    slot = adapter
                    existing = conn.execute(
                        "SELECT ts_ms FROM device_state WHERE device_id = ? AND slot = ?",
                        (device_id, slot),
                    ).fetchone()
                    if existing is None or int(existing["ts_ms"]) <= ts_ms:
                        conn.execute(
                            """
                            INSERT INTO device_state (
                                device_id, slot, ts_ms, package_name, title, summary, payload_json, updated_at_ms
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(device_id, slot) DO UPDATE SET
                                ts_ms=excluded.ts_ms,
                                package_name=excluded.package_name,
                                title=excluded.title,
                                summary=excluded.summary,
                                payload_json=excluded.payload_json,
                                updated_at_ms=excluded.updated_at_ms
                            """,
                            (device_id, slot, ts_ms, package_name, title, summary, payload_json, now_ms),
                        )
        return accepted

    def _iso(self, ts_ms: int) -> str:
        return datetime.fromtimestamp(ts_ms / 1000.0, self.tz).isoformat()

    def query_recent_events(
        self,
        *,
        adapter: str | None = None,
        package_name: str | None = None,
        device_id: str | None = None,
        since_hours: float = 24.0,
        limit: int = 50,
    ) -> dict[str, object]:
        self._expire_interactions()
        cutoff_ms = int((time.time() - since_hours * 3600.0) * 1000)
        clauses = ["ts_ms >= ?"]
        args: list[Any] = [cutoff_ms]
        clauses.append("(adapter != 'interaction' OR event_id NOT GLOB 'ui2:*' OR received_at_ms > ?)")
        args.append(int((time.time() - INTERACTION_DAYS * 86400) * 1000))
        if adapter:
            clauses.append("adapter = ?")
            args.append(adapter)
        if package_name:
            clauses.append("package_name = ?")
            args.append(package_name)
        if device_id:
            clauses.append("device_id = ?")
            args.append(device_id)
        bounded = max(1, min(limit, _MAX_QUERY_LIMIT))
        args.append(bounded)
        sql = (
            "SELECT id, device_id, event_id, ts_ms, adapter, event_type, rule_id, "
            "package_name, title, summary, payload_json, received_at_ms "
            f"FROM events WHERE {' AND '.join(clauses)} "
            "ORDER BY ts_ms DESC, id DESC LIMIT ?"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        items = [
            {
                "id": int(row["id"]),
                "device_id": row["device_id"],
                "event_id": row["event_id"],
                "ts_ms": row["ts_ms"],
                "received_at_ms": row["received_at_ms"],
                "received_at_iso": self._iso(int(row["received_at_ms"])),
                "ts_iso": self._iso(int(row["ts_ms"])),
                "adapter": row["adapter"],
                "event_type": row["event_type"],
                "rule_id": row["rule_id"],
                "package_name": row["package_name"],
                "title": row["title"],
                "summary": row["summary"],
                "payload": json.loads(row["payload_json"]),
            }
            for row in rows
        ]
        return {
            "queried_at": datetime.now(UTC).isoformat(),
            "count": len(items),
            "events": items,
        }

    def stream_tail(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0])

    @staticmethod
    def _append_adapter_clause(
        clauses: list[str],
        args: list[Any],
        *,
        adapter: str | None,
        adapters: Sequence[str] | None,
    ) -> None:
        if adapters is not None:
            cleaned = [a for a in adapters if a]
            if "*" in cleaned:
                return
            if not cleaned:
                clauses.append("1 = 0")
                return
            if len(cleaned) == 1:
                clauses.append("adapter = ?")
                args.append(cleaned[0])
            else:
                placeholders = ",".join("?" for _ in cleaned)
                clauses.append(f"adapter IN ({placeholders})")
                args.extend(cleaned)
            return
        if adapter and adapter != "*":
            clauses.append("adapter = ?")
            args.append(adapter)

    def query_stream_events(
        self,
        *,
        adapter: str | None = "interaction",
        adapters: Sequence[str] | None = None,
        package_name: str | None = None,
        device_id: str | None = None,
        since_hours: float = 6.0,
        until_ms: int | None = None,
        since_ms: int | None = None,
        through_id: int | None = None,
        after_id: int | None = None,
        max_events: int = 15_000,
        order_by_id: bool = False,
        newest_first: bool = False,
    ) -> list[dict[str, object]]:
        """读取原始事件流，供 Filter / Adapter 管线消费（保留自增 id 血缘）。

        - ``adapters``：显式指定多个采集适配器（如 ``["notification", "media"]`` 或 ``["*"]`` 全量）；传入时优先于 ``adapter``。
        - ``order_by_id=True``：严格按 ``id ASC`` 分页，供增量水位线扫描使用，避免乱序补传漏读。
        - ``newest_first=True``：取时间窗内最新的 ``max_events`` 条，返回时仍保持正序。
        """
        self._expire_interactions()
        cutoff_ms = int((time.time() - since_hours * 3600.0) * 1000)
        clauses = ["ts_ms >= ?"]
        args: list[Any] = [cutoff_ms if since_ms is None else since_ms]
        if through_id is not None:
            clauses.append("id <= ?")
            args.append(through_id)
        if until_ms is not None:
            clauses.append("ts_ms <= ?")
            args.append(int(until_ms))
        clauses.append("(adapter != 'interaction' OR event_id NOT GLOB 'ui2:*' OR received_at_ms > ?)")
        args.append(int((time.time() - INTERACTION_DAYS * 86400) * 1000))
        self._append_adapter_clause(clauses, args, adapter=adapter, adapters=adapters)
        if package_name:
            clauses.append("package_name = ?")
            args.append(package_name)
        if device_id:
            clauses.append("device_id = ?")
            args.append(device_id)
        if after_id is not None:
            clauses.append("id > ?")
            args.append(after_id)
        bounded = max(1, min(max_events, 50_000))
        args.append(bounded)
        if order_by_id:
            order_sql = "ORDER BY id ASC"
        elif newest_first:
            order_sql = "ORDER BY ts_ms DESC, id DESC"
        else:
            order_sql = "ORDER BY ts_ms ASC, id ASC"
        # 续页沿 INTEGER PRIMARY KEY 前进，避免每批都走时间索引再对整窗排序。
        source = "events NOT INDEXED" if order_by_id and after_id else "events"
        sql = (
            "SELECT id, device_id, event_id, ts_ms, adapter, event_type, rule_id, "
            "package_name, title, summary, payload_json, received_at_ms "
            f"FROM {source} WHERE {' AND '.join(clauses)} "
            f"{order_sql} LIMIT ?"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        if newest_first:
            rows = list(reversed(rows))
        return [self._row_to_stream_event(row) for row in rows]

    def query_stream_window(
        self,
        *,
        adapter: str | None = "interaction",
        adapters: Sequence[str] | None = None,
        package_name: str | None = None,
        device_id: str | None = None,
        since_hours: float = 6.0,
        until_ms: int | None = None,
        before_id: int | None = None,
        max_events: int = 15_000,
    ) -> tuple[list[dict[str, object]], dict[str, object]]:
        """按最新优先读取时间窗内的原始事件流，并附带实际覆盖区间与复合游标翻页元数据（避免同毫秒事件漏读）。"""
        self._expire_interactions()
        now_ms = int(time.time() * 1000)
        cutoff_ms = int(now_ms - since_hours * 3600.0 * 1000)
        end_ms = int(until_ms) if until_ms is not None else now_ms
        clauses = ["ts_ms >= ?"]
        args: list[Any] = [cutoff_ms]
        if until_ms is not None and before_id is not None:
            clauses.append("(ts_ms < ? OR (ts_ms = ? AND id < ?))")
            args.extend([end_ms, end_ms, int(before_id)])
        elif until_ms is not None:
            clauses.append("ts_ms <= ?")
            args.append(end_ms)
        clauses.append("(adapter != 'interaction' OR event_id NOT GLOB 'ui2:*' OR received_at_ms > ?)")
        args.append(int((time.time() - INTERACTION_DAYS * 86400) * 1000))
        self._append_adapter_clause(clauses, args, adapter=adapter, adapters=adapters)
        if package_name:
            clauses.append("package_name = ?")
            args.append(package_name)
        if device_id:
            clauses.append("device_id = ?")
            args.append(device_id)
        bounded = max(1, min(max_events, 50_000))
        args.append(bounded + 1)
        sql = (
            "SELECT id, device_id, event_id, ts_ms, adapter, event_type, rule_id, "
            "package_name, title, summary, payload_json, received_at_ms "
            f"FROM events WHERE {' AND '.join(clauses)} "
            "ORDER BY ts_ms DESC, id DESC LIMIT ?"
        )
        conn = self._connect()
        try:
            rows = conn.execute(sql, args).fetchall()
        finally:
            conn.close()
        raw_truncated = len(rows) > bounded
        overflow_row = rows[bounded] if raw_truncated else None
        if raw_truncated:
            rows = rows[:bounded]
        rows = list(reversed(rows))
        items = [self._row_to_stream_event(row) for row in rows]
        earliest_ts_ms = int(cast(int, items[0]["ts_ms"])) if items else None
        earliest_id = int(cast(int, items[0]["id"])) if items else None
        next_before_ts_ms: int | None = None
        next_before_id: int | None = None
        if raw_truncated and earliest_ts_ms is not None:
            if overflow_row is not None and int(overflow_row["ts_ms"]) == earliest_ts_ms:
                next_before_ts_ms = earliest_ts_ms
                next_before_id = earliest_id
            elif earliest_ts_ms > 1:
                next_before_ts_ms = earliest_ts_ms - 1
        coverage: dict[str, object] = {
            "requested_since_hours": since_hours,
            "requested_start_iso": self._iso(cutoff_ms),
            "requested_end_iso": self._iso(end_ms),
            "covered_start_iso": items[0]["ts_iso"] if items else None,
            "covered_end_iso": items[-1]["ts_iso"] if items else None,
            "raw_limit": bounded,
            "raw_truncated": raw_truncated,
            "items_truncated": False,
            "items_dropped": 0,
            "next_before_ts_ms": next_before_ts_ms,
            "next_before_id": next_before_id,
        }
        return items, coverage

    def _row_to_stream_event(self, row: sqlite3.Row) -> dict[str, object]:
        return {
            "id": int(row["id"]),
            "device_id": row["device_id"],
            "event_id": row["event_id"],
            "ts_ms": int(row["ts_ms"]),
            "ts_iso": self._iso(int(row["ts_ms"])),
            "received_at_ms": int(row["received_at_ms"]),
            "adapter": row["adapter"],
            "event_type": row["event_type"],
            "rule_id": row["rule_id"],
            "package_name": row["package_name"],
            "title": row["title"],
            "summary": row["summary"],
            "payload": json.loads(row["payload_json"]),
        }

    def query_raw_range(
        self,
        *,
        start_id: int | None = None,
        end_id: int | None = None,
        event_ids: Sequence[int] | None = None,
        adapter: str | None = None,
        package_name: str | None = None,
        device_id: str | None = None,
        limit: int = 100,
    ) -> dict[str, object]:
        """按自增 id 区间或显式 id 列表回溯原始事件原文。"""
        self._expire_interactions()
        if event_ids is not None and len(event_ids) == 0:
            return {
                "queried_at": datetime.now(UTC).isoformat(),
                "count": 0,
                "events": [],
            }
        clauses: list[str] = [
            "(adapter != 'interaction' OR event_id NOT GLOB 'ui2:*' OR received_at_ms > ?)"
        ]
        args: list[Any] = [int((time.time() - INTERACTION_DAYS * 86400) * 1000)]
        if event_ids is not None:
            bounded_ids = [int(x) for x in event_ids[:200]]
            placeholders = ",".join("?" for _ in bounded_ids)
            clauses.append(f"id IN ({placeholders})")
            args.extend(bounded_ids)
            effective_adapter = adapter
        else:
            if start_id is not None:
                clauses.append("id >= ?")
                args.append(int(start_id))
            if end_id is not None:
                clauses.append("id <= ?")
                args.append(int(end_id))
            # 区间回查默认维持 interaction 兼容语义；显式传 adapter 或 event_ids 时按指定/跨源查询。
            effective_adapter = adapter if adapter is not None else "interaction"
        if effective_adapter and effective_adapter != "*":
            clauses.append("adapter = ?")
            args.append(effective_adapter)
        if package_name:
            clauses.append("package_name = ?")
            args.append(package_name)
        if device_id:
            clauses.append("device_id = ?")
            args.append(device_id)
        bounded = max(1, min(limit, _MAX_QUERY_LIMIT))
        args.append(bounded)
        sql = (
            "SELECT id, device_id, event_id, ts_ms, adapter, event_type, rule_id, "
            "package_name, title, summary, payload_json, received_at_ms "
            f"FROM events WHERE {' AND '.join(clauses)} "
            "ORDER BY id ASC LIMIT ?"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        items = [
            {
                "id": int(row["id"]),
                "device_id": row["device_id"],
                "event_id": row["event_id"],
                "ts_ms": int(row["ts_ms"]),
                "ts_iso": self._iso(int(row["ts_ms"])),
                "adapter": row["adapter"],
                "event_type": row["event_type"],
                "rule_id": row["rule_id"],
                "package_name": row["package_name"],
                "title": row["title"],
                "summary": row["summary"],
                "payload": json.loads(row["payload_json"]),
            }
            for row in rows
        ]
        return {
            "queried_at": datetime.now(UTC).isoformat(),
            "count": len(items),
            "events": items,
        }

    def query_app_sessions(
        self,
        *,
        package_name: str | None = None,
        device_id: str | None = None,
        since_hours: float = 24.0,
        limit: int = 50,
    ) -> dict[str, object]:
        return self.query_recent_events(
            adapter="foreground",
            package_name=package_name,
            device_id=device_id,
            since_hours=since_hours,
            limit=limit,
        )

    def query_current_state(
        self,
        *,
        device_id: str | None = None,
        stale_after_seconds: int = 1800,
    ) -> dict[str, object]:
        now = datetime.now(UTC)
        now_ms = int(now.timestamp() * 1000)
        with self._connect() as conn:
            if device_id:
                rows = conn.execute(
                    "SELECT * FROM device_state WHERE device_id = ? ORDER BY slot ASC",
                    (device_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM device_state ORDER BY device_id ASC, slot ASC"
                ).fetchall()
        devices: dict[str, dict[str, object]] = {}
        for row in rows:
            dev = str(row["device_id"])
            ts_ms = int(row["ts_ms"])
            age_s = max(0.0, (now_ms - ts_ms) / 1000.0)
            status = "stale" if age_s > stale_after_seconds else "observed"
            devices.setdefault(dev, {})[str(row["slot"])] = {
                "status": status,
                "age_seconds": round(age_s, 1),
                "observed_at_iso": self._iso(ts_ms),
                "package_name": row["package_name"],
                "title": row["title"],
                "summary": row["summary"],
                "payload": json.loads(row["payload_json"]),
            }
        return {
            "queried_at": now.isoformat(),
            "status": "unknown" if not devices else "observed",
            "devices": devices,
        }

    # --- 过滤/投影结果持久化存储（独立于原始 events 表，原流只追加不改写）---

    def latest_raw_id(self, *, adapter: str = "interaction") -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS max_id FROM events WHERE adapter = ?",
                (adapter,),
            ).fetchone()
        return int(row["max_id"]) if row is not None else 0

    def get_pipeline_watermark(self, view_id: str) -> dict[str, object] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT view_id, last_raw_id, pipeline_hash, raw_count, stored_count, updated_at_ms "
                "FROM pipeline_watermarks WHERE view_id = ?",
                (view_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "view_id": str(row["view_id"]),
            "last_raw_id": int(row["last_raw_id"]),
            "pipeline_hash": str(row["pipeline_hash"]),
            "raw_count": int(row["raw_count"]),
            "stored_count": int(row["stored_count"]),
            "updated_at_ms": int(row["updated_at_ms"]),
            "updated_at_iso": self._iso(int(row["updated_at_ms"])),
        }

    def clear_curated_view(self, view_id: str) -> int:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM curated_events WHERE view_id = ?", (view_id,))
            conn.execute("DELETE FROM pipeline_watermarks WHERE view_id = ?", (view_id,))
            conn.commit()
            return int(cur.rowcount or 0)

    def upsert_curated_events(
        self,
        view_id: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        last_raw_id: int,
        pipeline_hash: str,
        raw_processed: int,
        reset: bool = False,
    ) -> dict[str, int]:
        now_ms = int(time.time() * 1000)
        # 在进入写事务前完成 JSON 序列化，缩短 SQLite WAL 写锁持有时间
        prepared_rows = [
            (
                view_id,
                str(item["item_key"]),
                str(item["output_kind"]),
                str(item.get("device_id") or ""),
                int(item["ts_ms"]),
                int(item.get("end_ts_ms") or item["ts_ms"]),
                str(item.get("package_name") or ""),
                str(item.get("event_type") or ""),
                str(item.get("summary") or ""),
                int(item.get("source_start_id") or 0),
                int(item.get("source_end_id") or 0),
                json.dumps(item.get("source_ids") or [], ensure_ascii=False, separators=(",", ":")),
                json.dumps(item.get("payload") or {}, ensure_ascii=False, separators=(",", ":")),
                now_ms,
            )
            for item in rows
        ]
        written = len(prepared_rows)
        with self._connect() as conn:
            if reset:
                conn.execute("DELETE FROM curated_events WHERE view_id = ?", (view_id,))
                prev_raw_count = 0
            else:
                prev = conn.execute(
                    "SELECT raw_count FROM pipeline_watermarks WHERE view_id = ?",
                    (view_id,),
                ).fetchone()
                prev_raw_count = int(prev["raw_count"]) if prev is not None else 0

            if prepared_rows:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO curated_events (
                        view_id, item_key, output_kind, device_id, ts_ms, end_ts_ms,
                        package_name, event_type, summary,
                        source_start_id, source_end_id, source_ids_json,
                        payload_json, created_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    prepared_rows,
                )

            total_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM curated_events WHERE view_id = ?",
                (view_id,),
            ).fetchone()
            total_stored = int(total_row["cnt"]) if total_row is not None else 0

            conn.execute(
                """
                INSERT INTO pipeline_watermarks (
                    view_id, last_raw_id, pipeline_hash, raw_count, stored_count, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(view_id) DO UPDATE SET
                    last_raw_id = excluded.last_raw_id,
                    pipeline_hash = excluded.pipeline_hash,
                    raw_count = excluded.raw_count,
                    stored_count = excluded.stored_count,
                    updated_at_ms = excluded.updated_at_ms
                """,
                (
                    view_id,
                    int(last_raw_id),
                    pipeline_hash,
                    prev_raw_count + int(raw_processed),
                    total_stored,
                    now_ms,
                ),
            )
            conn.commit()
        return {"written": written, "total_stored": total_stored}

    def _row_to_curated_item(self, row: sqlite3.Row) -> dict[str, object]:
        return {
            "origin": "curated",
            "curated_id": int(row["id"]),
            "view_id": str(row["view_id"]),
            "item_key": str(row["item_key"]),
            "output_kind": str(row["output_kind"]),
            "device_id": str(row["device_id"]),
            "ts_ms": int(row["ts_ms"]),
            "ts_iso": self._iso(int(row["ts_ms"])),
            "end_ts_ms": int(row["end_ts_ms"]),
            "package_name": str(row["package_name"]),
            "event_type": str(row["event_type"]),
            "summary": str(row["summary"]),
            "source_event_ids": [int(row["source_start_id"]), int(row["source_end_id"])],
            "source_ids": json.loads(row["source_ids_json"]),
            "payload": json.loads(row["payload_json"]),
        }

    def query_curated_events(
        self,
        *,
        view_id: str,
        package_name: str | None = None,
        device_id: str | None = None,
        since_hours: float = 24.0,
        limit: int = 50,
    ) -> list[dict[str, object]]:
        self._expire_interactions()
        cutoff_ms = int((time.time() - since_hours * 3600.0) * 1000)
        clauses = ["view_id = ?", "ts_ms >= ?"]
        args: list[Any] = [view_id, cutoff_ms]
        if package_name:
            clauses.append("package_name = ?")
            args.append(package_name)
        if device_id:
            clauses.append("device_id = ?")
            args.append(device_id)
        bounded = max(1, min(limit, _MAX_QUERY_LIMIT))
        args.append(bounded)
        sql = (
            "SELECT id, view_id, item_key, output_kind, device_id, ts_ms, end_ts_ms, "
            "package_name, event_type, summary, source_start_id, source_end_id, "
            "source_ids_json, payload_json, created_at_ms "
            f"FROM curated_events WHERE {' AND '.join(clauses)} "
            "ORDER BY ts_ms DESC, id DESC LIMIT ?"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [self._row_to_curated_item(row) for row in reversed(rows)]

    def read_curated_snapshot(
        self,
        *,
        view_id: str,
        expected_pipeline_hash: str,
        adapters: Sequence[str] | None = None,
        package_name: str | None = None,
        device_id: str | None = None,
        since_hours: float = 24.0,
        limit: int = 50,
    ) -> tuple[dict[str, object] | None, list[dict[str, object]], list[dict[str, object]]]:
        """在单个 SQLite 只读事务快照内读取水位线、已落盘 curated 与尾部未同步原始事件，避免并发提交导致的重复或漏读。"""
        self._expire_interactions()
        now_s = time.time()
        cutoff_ms = int((now_s - since_hours * 3600.0) * 1000)
        expire_ms = int((now_s - INTERACTION_DAYS * 86400) * 1000)
        bounded = max(1, min(limit, _MAX_QUERY_LIMIT))
        effective_adapters: Sequence[str] = adapters if adapters is not None else ("interaction",)

        with self._connect() as conn:
            conn.execute("BEGIN")
            try:
                wm_row = conn.execute(
                    "SELECT view_id, last_raw_id, pipeline_hash, raw_count, stored_count, updated_at_ms "
                    "FROM pipeline_watermarks WHERE view_id = ?",
                    (view_id,),
                ).fetchone()
                wm: dict[str, object] | None = None
                if wm_row is not None:
                    wm = {
                        "view_id": str(wm_row["view_id"]),
                        "last_raw_id": int(wm_row["last_raw_id"]),
                        "pipeline_hash": str(wm_row["pipeline_hash"]),
                        "raw_count": int(wm_row["raw_count"]),
                        "stored_count": int(wm_row["stored_count"]),
                        "updated_at_ms": int(wm_row["updated_at_ms"]),
                        "updated_at_iso": self._iso(int(wm_row["updated_at_ms"])),
                    }

                if wm is None or str(wm.get("pipeline_hash") or "") != expected_pipeline_hash:
                    raw_clauses = [
                        "ts_ms >= ?",
                        "(adapter != 'interaction' OR event_id NOT GLOB 'ui2:*' OR received_at_ms > ?)",
                    ]
                    raw_args: list[Any] = [cutoff_ms, expire_ms]
                    self._append_adapter_clause(raw_clauses, raw_args, adapter=None, adapters=effective_adapters)
                    if package_name:
                        raw_clauses.append("package_name = ?")
                        raw_args.append(package_name)
                    if device_id:
                        raw_clauses.append("device_id = ?")
                        raw_args.append(device_id)
                    raw_args.append(bounded)
                    raw_rows = conn.execute(
                        "SELECT id, device_id, event_id, ts_ms, adapter, event_type, rule_id, "
                        "package_name, title, summary, payload_json, received_at_ms "
                        f"FROM events WHERE {' AND '.join(raw_clauses)} "
                        "ORDER BY ts_ms DESC, id DESC LIMIT ?",
                        raw_args,
                    ).fetchall()
                    return wm, [], [self._row_to_stream_event(r) for r in reversed(raw_rows)]

                cur_clauses = ["view_id = ?", "ts_ms >= ?"]
                cur_args: list[Any] = [view_id, cutoff_ms]
                if package_name:
                    cur_clauses.append("package_name = ?")
                    cur_args.append(package_name)
                if device_id:
                    cur_clauses.append("device_id = ?")
                    cur_args.append(device_id)
                cur_args.append(bounded)
                cur_rows = conn.execute(
                    "SELECT id, view_id, item_key, output_kind, device_id, ts_ms, end_ts_ms, "
                    "package_name, event_type, summary, source_start_id, source_end_id, "
                    "source_ids_json, payload_json, created_at_ms "
                    f"FROM curated_events WHERE {' AND '.join(cur_clauses)} "
                    "ORDER BY ts_ms DESC, id DESC LIMIT ?",
                    cur_args,
                ).fetchall()

                tail_clauses = [
                    "ts_ms >= ?",
                    "(adapter != 'interaction' OR event_id NOT GLOB 'ui2:*' OR received_at_ms > ?)",
                    "id > ?",
                ]
                tail_args: list[Any] = [cutoff_ms, expire_ms, int(cast(int, wm["last_raw_id"]))]
                self._append_adapter_clause(tail_clauses, tail_args, adapter=None, adapters=effective_adapters)
                if package_name:
                    tail_clauses.append("package_name = ?")
                    tail_args.append(package_name)
                if device_id:
                    tail_clauses.append("device_id = ?")
                    tail_args.append(device_id)
                tail_args.append(bounded)
                tail_rows = conn.execute(
                    "SELECT id, device_id, event_id, ts_ms, adapter, event_type, rule_id, "
                    "package_name, title, summary, payload_json, received_at_ms "
                    f"FROM events WHERE {' AND '.join(tail_clauses)} "
                    "ORDER BY ts_ms DESC, id DESC LIMIT ?",
                    tail_args,
                ).fetchall()
                return (
                    wm,
                    [self._row_to_curated_item(r) for r in reversed(cur_rows)],
                    [self._row_to_stream_event(r) for r in reversed(tail_rows)],
                )
            finally:
                conn.rollback()

    def curated_storage_stats(
        self,
        *,
        view_adapters: Mapping[str, Sequence[str]] | None = None,
    ) -> dict[str, object]:
        self._expire_interactions()
        expire_ms = int((time.time() - INTERACTION_DAYS * 86400) * 1000)
        with self._connect() as conn:
            adapter_rows = conn.execute(
                "SELECT adapter, COUNT(*) AS cnt, COALESCE(MAX(id), 0) AS max_id, MIN(ts_ms) AS min_ts_ms "
                "FROM events WHERE (adapter != 'interaction' OR event_id NOT GLOB 'ui2:*' OR received_at_ms > ?) "
                "GROUP BY adapter",
                (expire_ms,),
            ).fetchall()
            wm_rows = conn.execute(
                "SELECT view_id, last_raw_id, pipeline_hash, raw_count, stored_count, updated_at_ms "
                "FROM pipeline_watermarks ORDER BY view_id ASC"
            ).fetchall()
            cur_rows = conn.execute(
                "SELECT view_id, COUNT(*) AS cnt, SUM(LENGTH(payload_json)) AS payload_bytes, "
                "MIN(ts_ms) AS min_ts_ms, MAX(ts_ms) AS max_ts_ms "
                "FROM curated_events GROUP BY view_id"
            ).fetchall()
        counts_by_adapter: dict[str, int] = {}
        max_id_by_adapter: dict[str, int] = {}
        min_ts_by_adapter: dict[str, int] = {}
        for r in adapter_rows:
            adp = str(r["adapter"])
            counts_by_adapter[adp] = int(r["cnt"])
            max_id_by_adapter[adp] = int(r["max_id"])
            if r["min_ts_ms"] is not None:
                min_ts_by_adapter[adp] = int(r["min_ts_ms"])
        raw_total = counts_by_adapter.get("interaction", 0)
        raw_max_id = max_id_by_adapter.get("interaction", 0)
        by_view = {
            str(r["view_id"]): {
                "stored_rows": int(r["cnt"]),
                "payload_bytes": int(r["payload_bytes"] or 0),
                "min_ts_ms": int(r["min_ts_ms"]) if r["min_ts_ms"] is not None else None,
                "max_ts_ms": int(r["max_ts_ms"]) if r["max_ts_ms"] is not None else None,
            }
            for r in cur_rows
        }
        views: list[dict[str, object]] = []
        for wm in wm_rows:
            vid = str(wm["view_id"])
            last_id = int(wm["last_raw_id"])
            adapters = tuple(view_adapters[vid]) if (view_adapters and vid in view_adapters) else ("interaction",)
            latest_src_id = max((max_id_by_adapter.get(a, 0) for a in adapters), default=0)
            gap = max(0, latest_src_id - last_id)
            raw_min_candidates = [min_ts_by_adapter[a] for a in adapters if a in min_ts_by_adapter]
            oldest_raw_ts_ms = min(raw_min_candidates) if raw_min_candidates else None
            stats = by_view.get(vid, {"stored_rows": 0, "payload_bytes": 0, "min_ts_ms": None, "max_ts_ms": None})
            oldest_stored_ts_ms = stats["min_ts_ms"]
            entry: dict[str, object] = {
                "view_id": vid,
                "input_adapters": list(adapters),
                "last_raw_id": last_id,
                "latest_source_raw_id": latest_src_id,
                "pending_raw_id_gap": gap,
                "tail_caught_up": gap == 0,
                "pipeline_hash": str(wm["pipeline_hash"]),
                "raw_processed": int(wm["raw_count"]),
                "stored_rows": stats["stored_rows"],
                "payload_bytes": stats["payload_bytes"],
                "oldest_stored_ts_ms": oldest_stored_ts_ms,
                "oldest_raw_ts_ms": oldest_raw_ts_ms,
                "updated_at_iso": self._iso(int(wm["updated_at_ms"])),
                "history_note": "增量物化仅按 last_raw_id 向后追尾；如需扩大更早历史时间窗覆盖，请使用 materialize(..., rebuild=true)。",
            }
            if isinstance(oldest_stored_ts_ms, int):
                entry["oldest_stored_at_iso"] = self._iso(oldest_stored_ts_ms)
            if isinstance(oldest_raw_ts_ms, int):
                entry["oldest_raw_at_iso"] = self._iso(oldest_raw_ts_ms)
            views.append(entry)
        return {
            "db_path": str(self._db_path),
            "raw_interaction_count": raw_total,
            "latest_raw_interaction_id": raw_max_id,
            "raw_count_by_adapter": counts_by_adapter,
            "latest_raw_id_by_adapter": max_id_by_adapter,
            "materialized_views": views,
        }


class PhoneInformationProvider:
    """暴露给 userinformation 的统一只读证据接口。"""

    def __init__(self, store: PhoneEventStore, pipeline: Any | None = None) -> None:
        self._store = store
        self._pipeline = pipeline

    async def describe(self) -> Mapping[str, object]:
        queries: dict[str, object] = {
            "recent_events": {
                "description": "按适配器、包名或时间窗查询手机端侧采集到的事件（通知、前台会话、AppOps 传感器、媒体播放、网络/亮屏等）。",
                "parameters": RecentEventsParams.model_json_schema(),
            },
            "app_sessions": {
                "description": "查询手机前台应用会话切换记录（含停留时长，供时间日志与活动梳理参考）。",
                "parameters": AppSessionsParams.model_json_schema(),
            },
            "current_state": {
                "description": "读取手机最近一次上报的 foreground / media / device 状态；附 age_seconds 与 observed/stale 状态标记。",
                "parameters": CurrentStateParams.model_json_schema(),
            },
            "rules": {
                "description": "查看当前生效的端侧事件订阅规则列表。",
                "parameters": EmptyParams.model_json_schema(),
            },
        }
        if self._pipeline is not None:
            queries["interaction_digest"] = {
                "description": "读取经当前启用的降噪 Filter 与视图 Adapter 压缩后的手机行为摘要（含 source_event_ids 可回查原始流）。",
                "parameters": InteractionDigestParams.model_json_schema(),
            }
            queries["curated_events"] = {
                "description": "读取已落库保存的过滤/投影事件流；未配置 Filter、未落库或尚未同步的新增尾部事件自动回退返回原始 event。",
                "parameters": CuratedEventsParams.model_json_schema(),
            }
        return {"queries": queries}

    async def query(self, query: str, arguments: Mapping[str, object]) -> Mapping[str, object]:
        try:
            if query == "recent_events":
                p = RecentEventsParams.model_validate(dict(arguments))
                return self._store.query_recent_events(
                    adapter=p.adapter,
                    package_name=p.package_name,
                    device_id=p.device_id,
                    since_hours=p.since_hours,
                    limit=p.limit,
                )
            if query == "app_sessions":
                p = AppSessionsParams.model_validate(dict(arguments))
                return self._store.query_app_sessions(
                    package_name=p.package_name,
                    device_id=p.device_id,
                    since_hours=p.since_hours,
                    limit=p.limit,
                )
            if query == "current_state":
                p = CurrentStateParams.model_validate(dict(arguments))
                return self._store.query_current_state(
                    device_id=p.device_id,
                    stale_after_seconds=p.stale_after_seconds,
                )
            if query == "rules":
                _ = EmptyParams.model_validate(dict(arguments))
                return self._store.list_rules()
            if query == "interaction_digest" and self._pipeline is not None:
                p = InteractionDigestParams.model_validate(dict(arguments))
                target_meta = self._pipeline.get_module(p.view_adapter)
                view_adapters: tuple[str, ...] = (
                    target_meta.resolved_input_adapters()
                    if target_meta is not None and target_meta.role == "adapter"
                    else ("interaction",)
                )
                raw, coverage = self._store.query_stream_window(
                    adapters=view_adapters,
                    package_name=p.package_name,
                    device_id=p.device_id,
                    since_hours=p.since_hours,
                    until_ms=p.before_ts_ms,
                    before_id=p.before_id,
                )
                return cast(
                    Mapping[str, object],
                    self._pipeline.run_view(
                        raw,
                        adapter_id=p.view_adapter,
                        adapter_meta=target_meta,
                        tz_name=self._store.tz.key,
                        window_hours=p.since_hours,
                        coverage=coverage,
                        max_output_bytes=96_000,
                    ),
                )
            if query == "curated_events" and self._pipeline is not None:
                p = CuratedEventsParams.model_validate(dict(arguments))
                return cast(
                    Mapping[str, object],
                    self._pipeline.read_curated(
                        self._store,
                        view_id=p.view_id,
                        adapter=p.adapter,
                        package_name=p.package_name,
                        device_id=p.device_id,
                        since_hours=p.since_hours,
                        limit=p.limit,
                        auto_materialize=p.auto_materialize,
                    ),
                )
        except ValidationError:
            return {"error": "Invalid query arguments; see provider schema"}
        return {"error": f"Unknown query: {query}"}

"""微信 iLink context_token 持久化缓存（24 小时 TTL，按 Bot 身份 + user_id 隔离）。

iLink 每条出站回复都需要携带对应用户最近一次入站消息下发的 context_token。
- 写者（weixin_channel）按 bot_scope:user_id 落盘到 data_root/context_tokens.json；
- 读者（weixin_sender）以 read_only=True 每次从磁盘读取最新值，永不回写覆盖。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time


def bot_scope_for_token(token: str) -> str:
    """根据 Bot Token 生成不可逆短指纹，防止换绑后串用旧 Bot 的 context_token。"""
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()[:16]


class ContextTokenCache:
    """按 (bot_scope, user_id) 缓存最新的 iLink context_token。"""

    def __init__(
        self,
        *,
        ttl_seconds: float = 24 * 3600,
        store_path: Path | None = None,
        bot_scope: str = "",
        read_only: bool = False,
    ) -> None:
        self._ttl = max(60.0, float(ttl_seconds))
        self._store_path = store_path
        self._bot_scope = bot_scope.strip()
        self._read_only = read_only
        self._items: dict[str, tuple[str, float]] = {}
        self._load()

    def _make_key(self, user_id: str) -> str:
        uid = user_id.strip()
        if not uid:
            return ""
        return f"{self._bot_scope}:{uid}" if self._bot_scope else uid

    def put(self, user_id: str, token: str) -> None:
        if self._read_only:
            return
        key = self._make_key(user_id)
        val = token.strip()
        if not key or not val:
            return
        self._items[key] = (val, time.time())
        self._gc()
        self._save()

    def get(self, user_id: str) -> str | None:
        key = self._make_key(user_id)
        if not key:
            return None
        if self._read_only:
            self._items.clear()
            self._load()
        entry = self._items.get(key)
        if entry is None:
            self._load()
            entry = self._items.get(key)
        if entry is None:
            return None
        token, created_at = entry
        if time.time() - created_at > self._ttl:
            self._items.pop(key, None)
            if not self._read_only:
                self._save()
            return None
        return token

    def _gc(self) -> None:
        if len(self._items) < 512:
            return
        now = time.time()
        expired = [k for k, (_, ts) in self._items.items() if now - ts > self._ttl]
        for k in expired:
            self._items.pop(k, None)

    def _load(self) -> None:
        if self._store_path is None or not self._store_path.is_file():
            return
        try:
            raw = json.loads(self._store_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        now = time.time()
        for k, v in raw.items():
            if not isinstance(k, str) or not isinstance(v, dict):
                continue
            token = v.get("token")
            ts = v.get("ts")
            if isinstance(token, str) and isinstance(ts, (int, float)) and now - float(ts) <= self._ttl:
                self._items[k] = (token, float(ts))

    def _save(self) -> None:
        if self._read_only or self._store_path is None:
            return
        try:
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {k: {"token": tok, "ts": ts} for k, (tok, ts) in self._items.items()}
            tmp = self._store_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._store_path)
        except OSError:
            pass

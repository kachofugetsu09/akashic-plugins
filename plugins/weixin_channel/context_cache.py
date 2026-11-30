"""微信 iLink context_token 持久化缓存（24 小时 TTL）。

iLink 每条出站回复都需要携带对应用户最近一次入站消息下发的 context_token。
这里在内存缓存之外落盘到插件 data_root，重启或独立 sender 推送时均可复用。
"""

from __future__ import annotations

import json
from pathlib import Path
import time


class ContextTokenCache:
    """按 target user_id 缓存最新的 iLink context_token。"""

    def __init__(self, *, ttl_seconds: float = 24 * 3600, store_path: Path | None = None) -> None:
        self._ttl = max(60.0, float(ttl_seconds))
        self._store_path = store_path
        self._items: dict[str, tuple[str, float]] = {}
        self._load()

    def put(self, user_id: str, token: str) -> None:
        key = user_id.strip()
        val = token.strip()
        if not key or not val:
            return
        self._items[key] = (val, time.time())
        self._gc()
        self._save()

    def get(self, user_id: str) -> str | None:
        key = user_id.strip()
        if not key:
            return None
        entry = self._items.get(key)
        if entry is None:
            # 若磁盘有更新（如 channel 写入、sender 读取），尝试重新加载一次
            self._load()
            entry = self._items.get(key)
        if entry is None:
            return None
        token, created_at = entry
        if time.time() - created_at > self._ttl:
            self._items.pop(key, None)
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
        if self._store_path is None:
            return
        try:
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {k: {"token": tok, "ts": ts} for k, (tok, ts) in self._items.items()}
            tmp = self._store_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._store_path)
        except OSError:
            pass

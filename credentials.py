from __future__ import annotations

import asyncio
import fcntl
import json
import os
import sqlite3
import stat
from collections.abc import Mapping
from contextlib import AbstractContextManager, asynccontextmanager, closing
from pathlib import Path
from types import MappingProxyType
from typing import Any, AsyncIterator, Callable, cast

from core.common.file_io import run_file_io
from plugins.models.contract import AuthenticationError


class CredentialError(AuthenticationError):
    """Report a missing, malformed, or out-of-scope credential."""


class CredentialConnection(sqlite3.Connection):
    """仅保留最近一个身份的只读凭据，版本只在本连接上比较。"""

    credential: tuple[str, str, int, Mapping[str, str]] | None = None

    def try_data_version(self) -> int | None:
        """独占借用期间只探测一次，锁争用留给文件线程按原超时处理。"""
        timeout = self.execute("PRAGMA busy_timeout").fetchone()[0]
        self.execute("PRAGMA busy_timeout=0")
        try:
            return self.execute("PRAGMA data_version").fetchone()[0]
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode & 0xFF not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            return None
        finally:
            self.execute(f"PRAGMA busy_timeout={timeout}")

    def close(self) -> None:
        self.credential = None
        super().close()


class StoredCredentialHandle:
    """Expose one credential identity without granting registry-wide access."""

    def __init__(
        self,
        path: Path,
        connection_id: str,
        auth_identity: str,
        *,
        writable: bool,
        read_connection: Callable[[], AbstractContextManager[sqlite3.Connection]],
        warm_connection: Callable[[os.stat_result], AbstractContextManager[CredentialConnection | None]],
        before_write: Callable[[sqlite3.Connection, str], None],
    ) -> None:
        self._path = path
        self._connection_id = _required(connection_id, "connection_id")
        self._auth_identity = _required(auth_identity, "auth_identity")
        self._writable = writable
        self._read_connection = read_connection
        self._warm_connection = warm_connection
        self._before_write = before_write

    @property
    def connection_id(self) -> str:
        return self._connection_id

    @property
    def auth_identity(self) -> str:
        return self._auth_identity

    async def read(self) -> Mapping[str, str]:
        """Read only the credential bound to this exact scoped identity."""

        # 1. 文件权限不能随凭据缓存。空闲连接只检查版本，冷读仍在文件线程。
        info = _check_private_file(self._path)
        with self._warm_connection(info) as connection:
            if connection is not None and connection.credential is not None:
                cid, identity, version, value = connection.credential
                if (cid, identity) == (self._connection_id, self._auth_identity):
                    if connection.try_data_version() == version:
                        return value
                    connection.credential = None
        return await run_file_io(self._read)

    def _read(self) -> Mapping[str, str]:
        """先取版本再查凭据，避免把旧值发布到并发提交后的新版本。"""
        info = _check_private_file(self._path)
        with self._warm_connection(info) as connection:
            if connection is not None:
                return self._load(connection)
        with self._read_connection() as reader:
            return self._load(cast(CredentialConnection, reader))

    def _load(self, connection: CredentialConnection) -> Mapping[str, str]:
        version = connection.execute("PRAGMA data_version").fetchone()[0]
        row = connection.execute(
            """
            SELECT auth_kind, auth_payload
            FROM model_connections
            WHERE id = ? AND auth_id = ?
            """,
            (self._connection_id, self._auth_identity),
        ).fetchone()
        if row is None or not str(row[1]):
            raise CredentialError(
                f"credential is unavailable for connection {self._connection_id}"
            ).exception()
        value = MappingProxyType(_decode_payload(str(row[0]), str(row[1])))
        connection.credential = self._connection_id, self._auth_identity, version, value
        return value

    async def refresh(self, payload: Mapping[str, str]) -> None:
        """Replace this identity's token payload without changing model revision."""

        if not self._writable:
            raise PermissionError("model registry is read-only")
        encoded = _encode_payload(payload)
        await run_file_io(lambda: self._refresh(payload, encoded))

    def _refresh(self, payload: Mapping[str, str], encoded: str) -> None:
        _check_private_file(self._path)
        with closing(sqlite3.connect(self._path)) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT auth_kind
                FROM model_connections
                WHERE id = ? AND auth_id = ?
                """,
                (self._connection_id, self._auth_identity),
            ).fetchone()
            if row is None:
                raise CredentialError(
                    f"credential scope no longer exists: {self._connection_id}"
                ).exception()
            auth_kind = _auth_kind(payload, fallback=str(row[0]))
            self._before_write(connection, "refresh-credential")
            cursor = connection.execute(
                """
                UPDATE model_connections
                SET auth_kind = ?, auth_payload = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND auth_id = ?
                """,
                (
                    auth_kind,
                    encoded,
                    self._connection_id,
                    self._auth_identity,
                ),
            )
            if cursor.rowcount != 1:
                raise CredentialError(
                    f"credential scope changed during refresh: {self._connection_id}"
                ).exception()
            connection.commit()
        _secure_database_files(self._path)
        with self._warm_connection(self._path.stat()) as cached:
            if cached is not None:
                cached.credential = None

    @asynccontextmanager
    async def exclusive(self) -> AsyncIterator[None]:
        """Serialize one read-network-refresh sequence across processes."""

        if not self._writable:
            raise PermissionError("model registry is read-only")
        lock_path = self._path.with_name(f"{self._path.name}.credentials.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = lock_path.open("a+", encoding="utf-8")
        os.chmod(lock_path, 0o600)
        acquired = False
        try:
            while not acquired:
                try:
                    fcntl.flock(
                        lock_file.fileno(),
                        fcntl.LOCK_EX | fcntl.LOCK_NB,
                    )
                    acquired = True
                except BlockingIOError:
                    await asyncio.sleep(0.01)
            yield
        finally:
            if acquired:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            lock_file.close()


def encode_credential(payload: Mapping[str, str]) -> tuple[str, str]:
    """Encode a driver-owned credential in the compatible registry columns."""

    return _auth_kind(payload, fallback="opaque"), _encode_payload(payload)


def _auth_kind(payload: Mapping[str, str], *, fallback: str) -> str:
    value = payload.get("driver") or payload.get("kind") or fallback
    return _required(value, "credential kind")


def _encode_payload(payload: Mapping[str, str]) -> str:
    normalized: dict[str, str] = {}
    for key, value in payload.items():
        if not isinstance(key, str) or not key:
            raise ValueError("credential keys must be non-empty strings")
        if not isinstance(value, str):
            raise ValueError(f"credential value must be a string: {key}")
        normalized[key] = value
    if not normalized:
        raise ValueError("credential must not be empty")
    return json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))


def _decode_payload(auth_kind: str, encoded: str) -> dict[str, str]:
    try:
        raw: Any = json.loads(encoded)
    except json.JSONDecodeError as exc:
        raise CredentialError("credential payload is not valid JSON").exception() from exc
    if not isinstance(raw, dict) or not raw:
        raise CredentialError("credential payload must be a non-empty object").exception()
    result: dict[str, str] = {}
    for key, value in cast(dict[object, object], raw).items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise CredentialError("credential payload must contain only strings").exception()
        result[key] = value
    declared_kind = result.get("driver") or result.get("kind")
    if declared_kind is not None and declared_kind != auth_kind:
        raise CredentialError("credential kind does not match its stored metadata").exception()
    return result


def _required(value: str, name: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{name} must not be empty")
    return normalized


def _check_private_file(path: Path) -> os.stat_result:
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        raise CredentialError(f"model registry does not exist: {path}").exception() from None
    if not stat.S_ISREG(info.st_mode):
        raise CredentialError(f"model registry does not exist: {path}").exception()
    if info.st_mode & 0o077:
        raise CredentialError("model registry permissions must be 0600").exception()
    for suffix in ("-wal", "-shm"):
        try:
            mode = os.stat(f"{path}{suffix}").st_mode
        except FileNotFoundError:
            continue
        if mode & 0o077:
            raise CredentialError("model registry permissions must be 0600").exception()
    return info


def _secure_database_files(path: Path) -> None:
    for candidate in (
        path,
        path.with_name(f"{path.name}-wal"),
        path.with_name(f"{path.name}-shm"),
    ):
        if candidate.exists():
            os.chmod(candidate, 0o600)


__all__ = [
    "CredentialError",
    "StoredCredentialHandle",
    "encode_credential",
]

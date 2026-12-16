"""跨源行为研究执行器与可演化行为规律本（watch/patterns.md）。"""
from __future__ import annotations

import asyncio
import base64
import fcntl
import functools
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal, cast

from plugins.models.contract import ModelUsage

logger = logging.getLogger(__name__)

PATTERNS_FILE = "patterns.md"
PATTERNS_DIR = "patterns"
EVIDENCE_DIR = "evidence"
PATTERNS_LOCK_FILE = ".patterns.lock"
PATTERNS_TXN_FILE = ".patterns.txn.json"
PATTERNS_NEXT_ID_FILE = ".next_id"

MAX_ACTIVE_PATTERNS = 12
MAX_PATTERN_CHARS = 900
MAX_PATTERNS_DOC_CHARS = 10_000
MAX_EVIDENCE_BYTES = 32_768
EVIDENCE_KEEP_DAYS = 90
MAX_READ_SCAN_BYTES = 512 * 1024
MAX_SQLITE_SNAPSHOT_BYTES = 80 * 1024 * 1024
MAX_SNAPSHOT_DBS = 6
MAX_TOTAL_SNAPSHOT_BYTES = 160 * 1024 * 1024
MAX_TOTAL_SNAPSHOT_PAGES = 45_000
_TXN_VERSION = 2

VALID_STATUSES = ("候选", "初步支持", "多次复现", "受质疑")
_STATUS_SET = frozenset(VALID_STATUSES)
_PATTERN_HEAD_RE = re.compile(r"^##\s+(P\d{3,})\s+(.+?)\s*$")
_FIELD_RE = re.compile(r"^(状态|类型|更新|复验|适用|证据|限制|反例|竞争解释|可改变的判断|下次验证|证据索引)[：:]\s*(.*)$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EVIDENCE_FILENAME_RE = re.compile(r"^P\d{3,}-(\d{8})(?:-r\d+)?\.json$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_TXN_ARCHIVE_REL_RE = re.compile(r"^patterns/archive-\d{4}-\d{2}\.md$")
_TXN_EVIDENCE_REL_RE = re.compile(r"^patterns/evidence/P\d{3,}-\d{8}(?:-r\d+)?\.json$")

_STANDARD_DOC_HEADER_1 = "# 行为规律研究记录"
_STANDARD_DOC_HEADER_2 = (
    "> 由 `study` Loop 维护的可演化实证记录（活跃上限 12 条，总长上限 10,000 字）。"
    "候选与初步支持不直接等同于长期定论；涉及开口时机或判断口径的改动由 `meta` 经 `WATCH.md` + `[改]` 契约灰度回验。"
)
_REQUIRED_ENTRY_FIELDS = (
    "状态",
    "类型",
    "更新",
    "复验",
    "适用",
    "证据",
    "限制",
    "反例",
    "竞争解释",
    "可改变的判断",
    "下次验证",
)

_FORBIDDEN_PATH_TOKENS = (
    "model-registry",
    ".env",
    "read-token",
    "gcp-saved-tokens",
    ".pem",
    "config.input.json",
    "config.local.toml",
    "feishu",
    "api_key",
    "credential",
    "secret",
    "password",
    "veda.md",
    "sessions.db",
    "agent_tasks.db",
)

_EXCLUDED_PLUGIN_DB_PREFIXES = ("models-", "eventmail-", "drift-", "wake-", "ledger-")

# 进程内按 watch_root 维度的提交锁，防止取消/超时边沿产生重入写入。
_COMMIT_LOCKS_GUARD = threading.Lock()
_COMMIT_LOCKS: dict[Path, threading.Lock] = {}


def _get_commit_lock(watch_root: Path) -> threading.Lock:
    key = watch_root.resolve()
    with _COMMIT_LOCKS_GUARD:
        lock = _COMMIT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _COMMIT_LOCKS[key] = lock
        return lock


# seccomp-bpf 禁用 syscall 编号（x86_64）：进程/线程派生、联网/套接字、文件元数据及结构篡改、危险内核接口。
_SECCOMP_DENIED_X86_64 = (
    41, 42, 43, 44, 45, 46, 47, 49, 50, 53, 54, 55,  # socket/net
    56, 57, 58, 59, 62,  # clone/fork/vfork/execve/kill
    76, 77, 82, 83, 84, 85, 86, 87, 88, 90, 91, 92, 93, 94,  # fs & metadata mutation
    101, 132, 133, 155, 161, 165, 166,  # ptrace/utime/mknod/pivot/chroot/mount
    188, 189, 190, 197, 198, 199,  # xattr
    200, 234, 258, 259, 260, 261, 263, 264, 265, 266, 268, 280, 288,  # *at metadata/fs & accept4
    298, 299, 303, 304, 307, 316, 321, 322, 323,  # perf/recvmmsg/handle/bpf/execveat/userfaultfd
    424, 425, 426, 427, 435, 452,  # pidfd_send_signal/io_uring/clone3/fchmodat2
)

_SECCOMP_HELPER_CODE = f"""
class _StudySockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]

def _install_seccomp(_libc, _ctypes, _struct):
    _AUDIT_ARCH_X86_64 = 0xC000003E
    _SECCOMP_RET_ALLOW = 0x7FFF0000
    _SECCOMP_RET_ERRNO = 0x00050000
    _EPERM = 1
    _PR_SET_SECCOMP = 22
    _SECCOMP_MODE_FILTER = 2
    _BPF_LD, _BPF_W, _BPF_ABS = 0x00, 0x00, 0x20
    _BPF_JMP, _BPF_JEQ, _BPF_K = 0x05, 0x10, 0x00
    _BPF_RET = 0x06

    def _stmt(code, k):
        return _struct.pack("HBBI", code, 0, 0, k)

    def _jump(code, k, jt, jf):
        return _struct.pack("HBBI", code, jt, jf, k)

    _denied = {list(_SECCOMP_DENIED_X86_64)!r}
    _insns = [
        _stmt(_BPF_LD | _BPF_W | _BPF_ABS, 4),
        _jump(_BPF_JMP | _BPF_JEQ | _BPF_K, _AUDIT_ARCH_X86_64, 1, 0),
        _stmt(_BPF_RET | _BPF_K, _SECCOMP_RET_ERRNO | _EPERM),
        _stmt(_BPF_LD | _BPF_W | _BPF_ABS, 0),
    ]
    for _i, _nr in enumerate(_denied):
        _rem = len(_denied) - 1 - _i
        _insns.append(_jump(_BPF_JMP | _BPF_JEQ | _BPF_K, _nr, _rem + 1, 0))
    _insns.append(_stmt(_BPF_RET | _BPF_K, _SECCOMP_RET_ALLOW))
    _insns.append(_stmt(_BPF_RET | _BPF_K, _SECCOMP_RET_ERRNO | _EPERM))

    _prog = b"".join(_insns)
    _buf = _ctypes.create_string_buffer(_prog)
    _fprog = _StudySockFprog(len(_insns), _ctypes.addressof(_buf))
    if _libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, _ctypes.byref(_fprog)) != 0:
        raise OSError(f"seccomp prctl failed errno={{_ctypes.get_errno()}}")
"""

# 在 unshare -r -n 子进程内执行：严格落实 RLIMIT + Landlock ABI>=4（工作区仅列允许目录、逐文件只读）+ seccomp-bpf，最后 exec。
_SANDBOX_RUNNER = (
    r"""
import collections
import csv
import ctypes
import datetime
import itertools
import json
import math
import os
import pathlib
import re
import resource
import sqlite3
import statistics
import struct
import sys

try:
    import zoneinfo  # noqa: F401
except Exception:
    pass
"""
    + _SECCOMP_HELPER_CODE
    + r"""
_payload = json.loads(sys.stdin.read())
sys.stdin.close()

_WS = _payload["workspace"]
_SYS_DIRS = _payload["sys_dirs"]
_WS_LIST_DIRS = _payload["ws_list_dirs"]
_RO_FILES = _payload["ro_files"]
_DB_SNAPSHOTS = _payload["db_snapshots"]
_CODE = _payload["code"]
_CPU_S = int(_payload["cpu_seconds"])
_MEM_B = int(_payload["mem_bytes"])

# 1. 强制全部内核资源配额（任一失败直接中止，禁止静默降级）
resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
resource.setrlimit(resource.RLIMIT_CPU, (_CPU_S, _CPU_S))
resource.setrlimit(resource.RLIMIT_AS, (_MEM_B, _MEM_B))
_nofile_soft, _nofile_hard = resource.getrlimit(resource.RLIMIT_NOFILE)
_nofile_cap = min(128, _nofile_hard) if _nofile_hard != resource.RLIM_INFINITY else 128
resource.setrlimit(resource.RLIMIT_NOFILE, (_nofile_cap, _nofile_cap))

# 2. Linux Landlock（强制 ABI >= 4：涵盖 REFER/TRUNCATE/NET，工作区目录仅 FS_READ_DIR，文件内容逐文件 FS_READ_FILE）
_libc = ctypes.CDLL("libc.so.6", use_errno=True)
_SYS_CREATE = 444
_SYS_ADD = 445
_SYS_RESTRICT = 446
_PR_SET_NO_NEW_PRIVS = 38
_RULE_PATH_BENEATH = 1

_FS_READ_FILE = 1 << 2
_FS_READ_DIR = 1 << 3

_abi = _libc.syscall(_SYS_CREATE, 0, 0, 1)
if _abi < 4:
    sys.stderr.write(f"landlock ABI >= 4 required, got abi={_abi} errno={ctypes.get_errno()}\n")
    sys.exit(86)

_handled_fs = (1 << 15) - 1  # FS_EXECUTE..FS_TRUNCATE (includes REFER & TRUNCATE)
if _abi >= 5:
    _handled_fs |= (1 << 15)  # IOCTL_DEV
_handled_net = 3  # BIND_TCP | CONNECT_TCP
_scoped = 3 if _abi >= 6 else 0  # ABSTRACT_UNIX_SOCKET | SIGNAL

if _abi >= 6:
    _attr = struct.pack("<QQQ", _handled_fs, _handled_net, _scoped)
else:
    _attr = struct.pack("<QQ", _handled_fs, _handled_net)

_rfd = _libc.syscall(_SYS_CREATE, ctypes.c_char_p(_attr), len(_attr), 0)
if _rfd < 0:
    sys.stderr.write(f"landlock create_ruleset failed: errno={ctypes.get_errno()}\n")
    sys.exit(86)

def _ll_allow(path_str: str, mask: int) -> None:
    try:
        fd = os.open(path_str, os.O_PATH | os.O_CLOEXEC)
    except OSError:
        return
    try:
        rule = struct.pack("<Qi", mask, fd)
        rc = _libc.syscall(_SYS_ADD, _rfd, _RULE_PATH_BENEATH, ctypes.c_char_p(rule), 0)
        if rc != 0:
            sys.stderr.write(f"landlock add_rule failed for {path_str}: errno={ctypes.get_errno()}\n")
            sys.exit(86)
    finally:
        os.close(fd)

for _d in _SYS_DIRS:
    _ll_allow(_d, _FS_READ_FILE | _FS_READ_DIR)
for _d in _WS_LIST_DIRS:
    _ll_allow(_d, _FS_READ_DIR)
for _f in _RO_FILES:
    _ll_allow(_f, _FS_READ_FILE)
for _snap in _DB_SNAPSHOTS.values():
    _ll_allow(_snap, _FS_READ_FILE)

if _libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
    sys.stderr.write(f"prctl NO_NEW_PRIVS failed: errno={ctypes.get_errno()}\n")
    sys.exit(86)
if _libc.syscall(_SYS_RESTRICT, _rfd, 0) != 0:
    sys.stderr.write(f"landlock restrict_self failed: errno={ctypes.get_errno()}\n")
    sys.exit(86)
os.close(_rfd)
_install_seccomp(_libc, ctypes, struct)

# 3. 路由白名单 SQLite 连接至静态一致性快照（snapshot 由父进程以 sqlite3.backup 生成，天然 WAL-safe）
_orig_sq_connect = sqlite3.connect
def _ro_sq_connect(database, *args, **kwargs):
    if isinstance(database, (str, bytes, os.PathLike)):
        text = os.fspath(database)
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        if text != ":memory:":
            raw_path = text[5:].split("?", 1)[0] if text.startswith("file:") else text
            try:
                resolved = str(pathlib.Path(raw_path).resolve())
            except OSError:
                resolved = os.path.abspath(raw_path)
            snap_path = _DB_SNAPSHOTS.get(resolved)
            if snap_path is not None:
                database = f"file:{snap_path}?mode=ro&immutable=1"
                kwargs["uri"] = True
            else:
                # 非白名单路径不加 immutable=1，由 Landlock 直接拦截
                database = f"file:{resolved}?mode=ro"
                kwargs["uri"] = True
    return _orig_sq_connect(database, *args, **kwargs)
sqlite3.connect = _ro_sq_connect

_ns = {"__name__": "__main__", "WORKSPACE": _WS}
exec(compile(_CODE, "<study_python>", "exec"), _ns)
"""
)

_SANDBOX_PROBE_CODE = (
    r"""
import ctypes, os, resource, socket, sqlite3, struct, sys
"""
    + _SECCOMP_HELPER_CODE
    + r"""
resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
_nofile_soft, _nofile_hard = resource.getrlimit(resource.RLIMIT_NOFILE)
_nofile_cap = min(128, _nofile_hard) if _nofile_hard != resource.RLIM_INFINITY else 128
resource.setrlimit(resource.RLIMIT_NOFILE, (_nofile_cap, _nofile_cap))

libc = ctypes.CDLL("libc.so.6", use_errno=True)
abi = libc.syscall(444, 0, 0, 1)
if abi < 4:
    sys.exit(11)
handled_fs = (1 << 15) - 1
if abi >= 5:
    handled_fs |= (1 << 15)
attr = struct.pack("<QQQ", handled_fs, 3, 3) if abi >= 6 else struct.pack("<QQ", handled_fs, 3)
rfd = libc.syscall(444, ctypes.c_char_p(attr), len(attr), 0)
if rfd < 0:
    sys.exit(12)
if libc.prctl(38, 1, 0, 0, 0) != 0:
    sys.exit(13)
if libc.syscall(446, rfd, 0) != 0:
    sys.exit(14)
os.close(rfd)
_install_seccomp(libc, ctypes, struct)

# 验证零写、禁网、禁 fork 与禁元数据修改均已由内核生效
for _fn, _code_id in (
    (lambda: open("/tmp/.study_probe_should_fail", "w").write("x"), 15),
    (lambda: socket.socket(), 16),
    (lambda: os.fork(), 17),
    (lambda: os.chmod("/tmp", 0o777), 18),
    (lambda: os.utime("/tmp", None), 19),
):
    try:
        _fn()
        sys.exit(_code_id)
    except (PermissionError, OSError):
        pass

_mem = sqlite3.connect(":memory:")
assert _mem.execute("SELECT 1").fetchone()[0] == 1
_mem.close()
print(f"OK abi={abi}+seccomp")
"""
)


@functools.lru_cache(maxsize=1)
def probe_python_sandbox() -> tuple[bool, str]:
    """探测 OS 级隔离（unshare -r -n + Landlock ABI>=4 + seccomp-bpf + RLIMIT）是否完整可用。"""
    if sys.platform != "linux":
        return False, f"unsupported platform: {sys.platform}"
    if platform.machine() not in ("x86_64", "amd64"):
        return False, f"unsupported arch for seccomp-bpf: {platform.machine()}"
    unshare_bin = shutil.which("unshare")
    if not unshare_bin:
        return False, "unshare binary not found"
    try:
        proc = subprocess.run(
            [unshare_bin, "-r", "-n", sys.executable, "-I", "-c", _SANDBOX_PROBE_CODE],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"probe failed: {error}"
    if proc.returncode == 0 and proc.stdout.strip().startswith("OK"):
        return True, proc.stdout.strip()
    detail = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()[:200]
    return False, f"os sandbox unavailable ({detail})"


def clear_sandbox_probe_cache() -> None:
    probe_python_sandbox.cache_clear()


def _is_forbidden_path(text: str) -> bool:
    low = text.lower()
    return any(tok in low for tok in _FORBIDDEN_PATH_TOKENS)


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _resolve_authorized_dir(parent: Path, name: str) -> Path | None:
    """校验授权根目录本身未通过 symlink 逃逸出父目录边界且不命中敏感词。"""
    cand = parent / name
    try:
        if not cand.is_dir():
            return None
        resolved = cand.resolve()
        if not _is_within(resolved, parent) or _is_forbidden_path(str(resolved)):
            return None
        return resolved
    except OSError:
        return None


def _db_total_size(db_path: Path) -> int:
    total = db_path.stat().st_size
    wal_path = db_path.parent / (db_path.name + "-wal")
    if wal_path.is_file():
        total += wal_path.stat().st_size
    return total


def _is_allowed_plugin_db(
    db_path: Path,
    plugin_data_dir: Path,
    *,
    max_single_bytes: int = MAX_SQLITE_SNAPSHOT_BYTES,
) -> Path | None:
    if not db_path.is_file():
        return None
    plugin_dir_name = db_path.parent.name.lower()
    if any(plugin_dir_name.startswith(pref) for pref in _EXCLUDED_PLUGIN_DB_PREFIXES):
        return None
    try:
        rp = db_path.resolve()
        if not _is_within(rp, plugin_data_dir) or _is_forbidden_path(str(rp)) or _is_forbidden_path(db_path.name):
            return None
        if _db_total_size(rp) > max_single_bytes:
            return None
        return rp
    except OSError:
        return None


def _build_readonly_whitelist(workspace_root: Path) -> tuple[list[str], list[str], list[str], list[Path]]:
    """构造严格白名单：系统目录、工作区仅列目录、逐文件校验的只读文件、以及合法 SQLite 源路径。"""
    ws = workspace_root.resolve()
    watch_dir = _resolve_authorized_dir(ws, "watch")
    memory_dir = _resolve_authorized_dir(ws, "memory")
    topics_dir = _resolve_authorized_dir(memory_dir, "topics") if memory_dir is not None else None
    plugin_data_dir = _resolve_authorized_dir(ws, "plugin-data")

    sys_dirs_set: set[str] = set()
    ws_list_dirs_set: set[str] = set()
    ro_files_set: set[str] = set()
    db_sources: list[Path] = []

    # 1. Python 系统只读运行时路径（不授 FS_EXECUTE）
    for sys_path in (
        "/usr",
        "/lib",
        "/lib64",
        sys.prefix,
        sys.base_prefix,
        "/usr/share/zoneinfo",
        "/etc/ld.so.cache",
        "/etc/localtime",
    ):
        p = Path(sys_path)
        if not p.exists():
            continue
        rp = p.resolve()
        if rp.is_dir():
            sys_dirs_set.add(str(rp))
        elif rp.is_file():
            ro_files_set.add(str(rp))

    # 2. 工作区子目录仅授 FS_READ_DIR（列目录），其下文件必须逐个通过敏感词与 symlink 校验后才授 FS_READ_FILE
    if watch_dir is not None:
        for sub, pat in (
            ("timeline", "*.md"),
            ("journal", "*.md"),
            ("events", "*.jsonl"),
            ("patterns", "*.md"),
            ("patterns/evidence", "*.json"),
        ):
            cand_dir = watch_dir / sub
            if not cand_dir.is_dir():
                continue
            r_dir = cand_dir.resolve()
            if not _is_within(r_dir, watch_dir) or _is_forbidden_path(str(r_dir)):
                continue
            ws_list_dirs_set.add(str(r_dir))
            for item in sorted(r_dir.glob(pat)):
                if not item.is_file() or item.name.startswith("."):
                    continue
                rp = item.resolve()
                if _is_within(rp, r_dir) and not _is_forbidden_path(item.name) and not _is_forbidden_path(str(rp)):
                    ro_files_set.add(str(rp))

    # 3. 工作区明确允许的单文件白名单
    single_candidates: list[tuple[Path, Path]] = []
    if watch_dir is not None:
        single_candidates.extend(
            (
                (watch_dir / "patterns.md", watch_dir),
                (watch_dir / "questions.md", watch_dir),
                (watch_dir / "notes.md", watch_dir),
                (watch_dir / "WATCH.md", watch_dir),
                (watch_dir / "archive.md", watch_dir),
                (watch_dir / "cases.md", watch_dir),
            )
        )
    if memory_dir is not None:
        single_candidates.append((memory_dir / "MEMORY.md", memory_dir))
    for cand, anchor in single_candidates:
        if cand.is_file():
            rp = cand.resolve()
            if _is_within(rp, anchor) and not _is_forbidden_path(str(rp)):
                ro_files_set.add(str(rp))

    # 4. memory/topics/*.md（逐文件校验，排除 symlink 逃逸与敏感词，绝不暴露 VEDA.md）
    if topics_dir is not None:
        for topic in sorted(topics_dir.glob("*.md")):
            if not topic.is_file() or topic.name.startswith("."):
                continue
            rp = topic.resolve()
            if _is_within(rp, topics_dir) and not _is_forbidden_path(topic.name) and not _is_forbidden_path(str(rp)):
                ro_files_set.add(str(rp))

    # 5. plugin-data/*/*.sqlite3（只记录源路径；实际由父进程 sqlite3.backup() 生成静态只读快照后授权）
    if plugin_data_dir is not None:
        seen_dbs: set[Path] = set()
        for db in sorted(plugin_data_dir.glob("*/*.sqlite3")):
            rp = _is_allowed_plugin_db(db, plugin_data_dir)
            if rp is not None and rp not in seen_dbs:
                seen_dbs.add(rp)
                db_sources.append(rp)

    return sorted(sys_dirs_set), sorted(ws_list_dirs_set), sorted(ro_files_set), db_sources


class _StudySnapshotManager:
    """用 sqlite3.backup() 在父进程生成一致性只读快照，带任务级库数/总字节/总页数硬上限与截止时间中断。"""

    def __init__(
        self,
        *,
        max_dbs: int = MAX_SNAPSHOT_DBS,
        max_single_bytes: int = MAX_SQLITE_SNAPSHOT_BYTES,
        max_total_bytes: int = MAX_TOTAL_SNAPSHOT_BYTES,
        max_total_pages: int = MAX_TOTAL_SNAPSHOT_PAGES,
    ) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="watch-study-snaps-")
        self._dir = Path(self._tmpdir.name)
        self._cache: dict[str, tuple[tuple[int, int], Path, int]] = {}
        self._seq = 0
        self._max_dbs = max(1, max_dbs)
        self._max_single_bytes = max(4096, max_single_bytes)
        self._max_total_bytes = max(4096, max_total_bytes)
        self._max_total_pages = max(1, max_total_pages)
        self._copied_pages = 0

    def _sort_candidates(self, db_paths: Sequence[Path]) -> list[tuple[Path, tuple[int, int], int]]:
        ranked: list[tuple[int, str, Path, tuple[int, int], int]] = []
        seen: set[str] = set()
        for db_path in db_paths:
            key = str(db_path)
            if key in seen:
                continue
            seen.add(key)
            try:
                st = db_path.stat()
                wal_path = db_path.parent / (db_path.name + "-wal")
                if wal_path.is_file():
                    wal_st = wal_path.stat()
                    wal_mtime = wal_st.st_mtime_ns
                    wal_size = wal_st.st_size
                else:
                    wal_mtime = 0
                    wal_size = 0
                sig = (st.st_mtime_ns, wal_mtime)
                est_bytes = st.st_size + wal_size
                ranked.append((max(st.st_mtime_ns, wal_mtime), key, db_path, sig, est_bytes))
            except OSError:
                continue
        ranked.sort(key=lambda item: (-item[0], item[1]))
        return [(item[2], item[3], item[4]) for item in ranked]

    def get_snapshots(
        self,
        db_paths: Sequence[Path],
        *,
        deadline: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, str]:
        mapping: dict[str, str] = {}
        mapped_bytes = 0
        for db_path, sig, est_bytes in self._sort_candidates(db_paths):
            if cancel_event is not None and cancel_event.is_set():
                raise TimeoutError("snapshot cancelled")
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("snapshot deadline exceeded")
            if len(mapping) >= self._max_dbs:
                break

            key = str(db_path)
            cached = self._cache.get(key)
            if cached is not None and cached[0] == sig and cached[1].is_file():
                snap_size = cached[2]
                if mapped_bytes + snap_size <= self._max_total_bytes:
                    mapping[key] = str(cached[1])
                    mapped_bytes += snap_size
                continue

            if est_bytes > self._max_single_bytes or mapped_bytes + est_bytes > self._max_total_bytes:
                logger.info(
                    "[watch/study] 跳过超额 SQLite 快照（%s，估算 %dB，累计 %dB / 上限 %dB）",
                    db_path.name,
                    est_bytes,
                    mapped_bytes,
                    self._max_total_bytes,
                )
                continue
            if self._copied_pages >= self._max_total_pages:
                logger.info("[watch/study] 已达任务级 SQLite 快照总页数上限（%d 页），停止继续备份", self._max_total_pages)
                break

            self._seq += 1
            snap_file = self._dir / f"snap_{self._seq}.sqlite3"
            tmp_snap = self._dir / f".snap_{self._seq}.tmp"
            prev_remaining: list[int | None] = [None]
            db_pages_copied = 0
            aborted_for_timeout = False

            def _on_progress(_status: int, remaining: int, total: int) -> None:
                nonlocal db_pages_copied, aborted_for_timeout
                if cancel_event is not None and cancel_event.is_set():
                    aborted_for_timeout = True
                    raise TimeoutError("snapshot cancelled")
                if deadline is not None and time.monotonic() >= deadline:
                    aborted_for_timeout = True
                    raise TimeoutError("snapshot deadline exceeded")
                if total > 0:
                    if prev_remaining[0] is None:
                        delta = max(0, total - remaining)
                    else:
                        delta = max(0, prev_remaining[0] - remaining)
                    prev_remaining[0] = remaining
                    db_pages_copied += delta
                    if self._copied_pages + db_pages_copied > self._max_total_pages:
                        raise RuntimeError("snapshot page budget exceeded")

            try:
                rem_timeout = 2.0 if deadline is None else max(0.05, min(2.0, deadline - time.monotonic()))
                src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=rem_timeout)
                dst = sqlite3.connect(str(tmp_snap))
                try:
                    src.backup(dst, pages=256, progress=_on_progress, sleep=0.05)
                finally:
                    dst.close()
                    src.close()
                self._copied_pages += db_pages_copied
                actual_size = tmp_snap.stat().st_size
                if actual_size > self._max_single_bytes or mapped_bytes + actual_size > self._max_total_bytes:
                    tmp_snap.unlink(missing_ok=True)
                    logger.info("[watch/study] 快照落盘后超出总字节上限，已丢弃：%s（%dB）", db_path.name, actual_size)
                    continue
                os.replace(tmp_snap, snap_file)
                old_entry = self._cache.get(key)
                if old_entry is not None and old_entry[1] != snap_file:
                    try:
                        old_entry[1].unlink(missing_ok=True)
                    except OSError:
                        pass
                self._cache[key] = (sig, snap_file, actual_size)
                mapping[key] = str(snap_file)
                mapped_bytes += actual_size
            except TimeoutError:
                try:
                    tmp_snap.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            except Exception as error:
                try:
                    tmp_snap.unlink(missing_ok=True)
                except OSError:
                    pass
                if aborted_for_timeout:
                    raise TimeoutError("snapshot interrupted by deadline") from error
                logger.warning("[watch/study] 备份 SQLite 快照失败（%s）：%s", db_path, error)
        return mapping

    def close(self) -> None:
        self._cache.clear()
        self._tmpdir.cleanup()


@dataclass(frozen=True, slots=True)
class StudyBudget:
    max_model_calls: int = 14
    max_query_calls: int = 10
    max_tool_output_chars: int = 2400
    max_total_tool_chars: int = 18_000
    max_input_tokens: int = 280_000
    max_output_tokens_per_call: int = 4096
    max_wall_seconds: float = 300.0
    model_call_timeout_seconds: float = 180.0
    python_timeout_seconds: float = 20.0
    python_memory_bytes: int = 512 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class StudyCall:
    id: str
    name: str
    arguments: Mapping[str, object] | str


@dataclass(frozen=True, slots=True)
class StudyReply:
    content: str
    calls: tuple[StudyCall, ...]
    model: str = ""
    usage: ModelUsage | None = None
    reasoning_effort: str | None = None


StudyComplete = Callable[
    [Sequence[Mapping[str, object]], Sequence[Mapping[str, object]], int],
    Awaitable[StudyReply],
]


@dataclass(frozen=True, slots=True)
class PatternEntry:
    id: str
    title: str
    status: str
    kind: str
    updated: str
    recheck: str
    scope: str
    evidence: str
    limits: str
    counterexample: str
    alternatives: str
    impact: str
    next_check: str
    evidence_ref: str = ""

    def render(self) -> str:
        lines = [
            f"## {self.id} {self.title}",
            f"状态：{self.status}",
            f"类型：{self.kind}",
            f"更新：{self.updated}",
            f"复验：{self.recheck}",
            f"适用：{self.scope}",
            f"证据：{self.evidence}",
            f"限制：{self.limits}",
            f"反例：{self.counterexample}",
            f"竞争解释：{self.alternatives}",
            f"可改变的判断：{self.impact}",
            f"下次验证：{self.next_check}",
        ]
        if self.evidence_ref:
            lines.append(f"证据索引：{self.evidence_ref}")
        return "\n".join(lines)

    def to_panel_dict(self, today: date) -> dict[str, object]:
        days_left: int | None = None
        if _DATE_RE.fullmatch(self.recheck):
            try:
                days_left = (date.fromisoformat(self.recheck) - today).days
            except ValueError:
                days_left = None
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "kind": self.kind,
            "updated": self.updated,
            "recheck": self.recheck,
            "days_left": days_left,
            "scope": self.scope,
            "evidence": self.evidence,
            "limits": self.limits,
            "counterexample": self.counterexample,
            "alternatives": self.alternatives,
            "impact": self.impact,
            "next_check": self.next_check,
            "evidence_ref": self.evidence_ref,
        }


@dataclass(slots=True)
class StudyResult:
    status: Literal["complete", "budget_exhausted", "timeout", "error"]
    outcome: Literal["updated", "no_change", "inconclusive", "error"]
    changed_files: list[str]
    tool_actions: list[str]
    pattern_ids: list[str]
    model: str = ""
    requested_reasoning_effort: str | None = None
    effective_reasoning_effort: str | None = None
    model_calls: int = 0
    query_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    stop_reason: str = ""
    summary: str = ""

    def ledger_extra(self) -> dict[str, object]:
        return {
            "model": self.model,
            "requested_reasoning_effort": self.requested_reasoning_effort or "",
            "reasoning_effort": self.effective_reasoning_effort or "",
            "model_calls": self.model_calls,
            "query_calls": self.query_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "outcome": self.outcome,
            "pattern_ids": list(self.pattern_ids),
            "stop_reason": self.stop_reason,
            "summary": self.summary[:200],
        }


def _clean_field(raw: object, max_len: int) -> str:
    text = " ".join(str(raw or "").split()).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def parse_patterns_strict(content: str) -> tuple[list[PatternEntry], list[str]]:
    """严格解析 watch/patterns.md，区分空文档、标准文档与非结构化/重复字段/截断条目，绝不静默丢内容。"""
    entries: list[PatternEntry] = []
    errors: list[str] = []
    seen_ids: set[str] = set()
    cur_id = ""
    cur_title = ""
    fields: dict[str, list[str]] = {}
    cur_field = ""
    seen_header_1 = False
    seen_header_2 = False

    def flush() -> None:
        if not cur_id:
            return
        get = lambda k: " ".join(fields.get(k, ())).strip()
        if cur_id in seen_ids:
            errors.append(f"存在重复规律编号：{cur_id}")
        seen_ids.add(cur_id)
        missing = [k for k in _REQUIRED_ENTRY_FIELDS if not get(k)]
        if missing:
            errors.append(f"条目 {cur_id} 缺少必填字段：{', '.join(missing)}")
        status_val = get("状态")
        if status_val and status_val not in _STATUS_SET:
            errors.append(f"条目 {cur_id} 状态无效：{status_val}")
        for d_key in ("更新", "复验"):
            d_val = get(d_key)
            if d_val:
                try:
                    _ = date.fromisoformat(d_val)
                except ValueError:
                    errors.append(f"条目 {cur_id} 的 {d_key} 日期无效：{d_val}")
        entries.append(
            PatternEntry(
                id=cur_id,
                title=cur_title,
                status=status_val or "候选",
                kind=get("类型") or "行为关联",
                updated=get("更新"),
                recheck=get("复验"),
                scope=get("适用"),
                evidence=get("证据"),
                limits=get("限制"),
                counterexample=get("反例"),
                alternatives=get("竞争解释"),
                impact=get("可改变的判断"),
                next_check=get("下次验证"),
                evidence_ref=get("证据索引"),
            )
        )

    for lineno, raw in enumerate(content.splitlines(), 1):
        line = raw.strip()
        if not line or line == "---":
            continue
        if not cur_id:
            if line == _STANDARD_DOC_HEADER_1 and not seen_header_1:
                seen_header_1 = True
                continue
            if line == _STANDARD_DOC_HEADER_2 and not seen_header_2:
                seen_header_2 = True
                continue
            if m_head := _PATTERN_HEAD_RE.match(line):
                cur_id = m_head.group(1).strip()
                cur_title = m_head.group(2).strip()
                fields = {}
                cur_field = ""
                continue
            errors.append(f"第 {lineno} 行存在无法无损保留的内容：{line[:40]}")
            continue
        if m_head := _PATTERN_HEAD_RE.match(line):
            flush()
            cur_id = m_head.group(1).strip()
            cur_title = m_head.group(2).strip()
            fields = {}
            cur_field = ""
            continue
        if line.startswith("#") or line.startswith(">"):
            errors.append(f"第 {lineno} 行位于 {cur_id} 下不符合结构规范：{line[:40]}")
            continue
        if m_field := _FIELD_RE.match(line):
            f_name = m_field.group(1)
            if f_name in fields:
                errors.append(f"第 {lineno} 行在 {cur_id} 中重复出现字段：{f_name}")
            cur_field = f_name
            val = m_field.group(2).strip()
            fields[cur_field] = [val] if val else []
        elif cur_field:
            fields.setdefault(cur_field, []).append(line)
        else:
            errors.append(f"第 {lineno} 行位于 {cur_id} 下但缺少字段前缀：{line[:40]}")
    flush()
    return entries, errors


def parse_patterns(content: str) -> list[PatternEntry]:
    """解析 watch/patterns.md 为结构化条目列表（只读展示与摘要场景使用）。"""
    entries, _ = parse_patterns_strict(content)
    return entries


def parse_patterns_for_panel(content: str, today: date) -> dict[str, object]:
    entries = parse_patterns(content)
    items = [entry.to_panel_dict(today) for entry in entries]
    due_recheck = sum(
        1 for item in items
        if isinstance(item.get("days_left"), int) and cast(int, item["days_left"]) <= 0
    )
    by_status: dict[str, int] = {}
    for entry in entries:
        by_status[entry.status] = by_status.get(entry.status, 0) + 1
    return {
        "total": len(items),
        "due_recheck": due_recheck,
        "by_status": by_status,
        "items": items,
    }


def clip_patterns_for_context(content: str, limit: int, today: date | None = None) -> str:
    """按复验紧迫度与受质疑状态优先摘要 patterns.md，防止靠后的待复验规律被截断不可见。"""
    stripped = content.strip()
    if len(stripped) <= limit:
        return stripped
    entries = parse_patterns(stripped)
    if not entries:
        return stripped[: max(0, limit - 1)] + "…" if limit > 1 else stripped[:limit]

    ref_day = today or date.today()

    def _priority(entry: PatternEntry) -> tuple[int, int, str]:
        days_left = 9999
        if _DATE_RE.fullmatch(entry.recheck):
            try:
                days_left = (date.fromisoformat(entry.recheck) - ref_day).days
            except ValueError:
                days_left = 9999
        if entry.status == "受质疑":
            tier = 0
        elif days_left <= 0:
            tier = 1
        elif days_left <= 7:
            tier = 2
        elif entry.status == "多次复现":
            tier = 3
        elif entry.status == "初步支持":
            tier = 4
        else:
            tier = 5
        return (tier, days_left, entry.id)

    ordered = sorted(entries, key=_priority)
    notice = "\n……（已按受质疑/待复验优先摘要，完整全文见 watch/patterns.md）"
    usable = max(120, limit - len(notice))
    blocks: list[str] = []
    used = 0
    for entry in ordered:
        compact = (
            f"## {entry.id} {entry.title}\n"
            f"状态：{entry.status}｜复验：{entry.recheck}｜适用：{entry.scope}\n"
            f"证据：{entry.evidence}\n"
            f"反例：{entry.counterexample}\n"
            f"可改变的判断：{entry.impact}"
        )
        sep = 2 if blocks else 0
        if used + sep + len(compact) <= usable:
            blocks.append(compact)
            used += sep + len(compact)
            continue
        short_line = f"- {entry.id} [{entry.status}｜复验 {entry.recheck}] {entry.title}：{entry.impact[:60]}"
        if used + sep + len(short_line) <= usable:
            blocks.append(short_line)
            used += sep + len(short_line)
    if not blocks:
        return stripped[:usable] + notice
    return "\n\n".join(blocks) + notice


def render_patterns_doc(entries: Sequence[PatternEntry]) -> str:
    header = f"{_STANDARD_DOC_HEADER_1}\n\n{_STANDARD_DOC_HEADER_2}\n"
    if not entries:
        return header
    body = "\n\n---\n\n".join(entry.render() for entry in entries)
    return f"{header}\n{body}\n"


def _fsync_dir(dir_path: Path) -> None:
    try:
        dfd = os.open(str(dir_path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        _fsync_dir(path.parent)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def _next_pattern_id(active: Sequence[PatternEntry], patterns_dir: Path) -> tuple[str | None, str | None]:
    """计算下一个严格单调递增的 Pxxx 编号；归档目录、证据目录或计数器不可读时 fail-closed 拒写。"""
    max_num = 0
    for entry in active:
        if entry.id.startswith("P") and entry.id[1:].isdigit():
            max_num = max(max_num, int(entry.id[1:]))

    try:
        dir_exists = patterns_dir.exists()
    except OSError as error:
        return None, f"检查归档目录 {patterns_dir.name} 失败（{error}），拒绝分配新编号"

    if dir_exists:
        if not patterns_dir.is_dir():
            return None, f"归档路径 {patterns_dir.name} 不是目录，拒绝分配新编号"

        counter_path = patterns_dir / PATTERNS_NEXT_ID_FILE
        try:
            counter_exists = counter_path.exists()
        except OSError as error:
            return None, f"检查编号计数器 {counter_path.name} 失败（{error}），拒绝分配新编号"
        if counter_exists:
            try:
                raw_cnt = counter_path.read_text(encoding="utf-8").strip()
                if raw_cnt:
                    cnt_val = int(raw_cnt)
                    max_num = max(max_num, cnt_val - 1)
            except (OSError, ValueError) as error:
                return None, f"编号计数器 {counter_path.name} 读取或解析失败（{error}），拒绝分配新编号"

        try:
            with os.scandir(patterns_dir) as entries:
                arch_names = sorted(
                    de.name
                    for de in entries
                    if de.name.startswith("archive-") and de.name.endswith(".md") and de.is_file()
                )
        except OSError as error:
            return None, f"枚举归档目录 {patterns_dir.name} 失败（{error}），拒绝分配可能冲突的新编号"

        for arch_name in arch_names:
            arch = patterns_dir / arch_name
            try:
                text = arch.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as error:
                return None, f"历史归档 {arch.name} 不可读（{error}），拒绝分配可能冲突的新编号"
            for m in re.finditer(r"^##\s+P(\d{3,})\b", text, re.MULTILINE):
                max_num = max(max_num, int(m.group(1)))

        ev_dir = patterns_dir / EVIDENCE_DIR
        try:
            ev_exists = ev_dir.exists()
        except OSError as error:
            return None, f"检查证据目录 {ev_dir.name} 失败（{error}），拒绝分配新编号"
        if ev_exists:
            if not ev_dir.is_dir():
                return None, f"证据路径 {ev_dir.name} 不是目录，拒绝分配新编号"
            try:
                with os.scandir(ev_dir) as ev_entries:
                    for de in ev_entries:
                        if de.name.endswith(".json") and (m := re.match(r"^P(\d{3,})-", de.name)):
                            max_num = max(max_num, int(m.group(1)))
            except OSError as error:
                return None, f"枚举证据目录 {ev_dir.name} 失败（{error}），拒绝分配可能冲突的新编号"

    return f"P{max_num + 1:03d}", None


def _next_evidence_path(watch_root: Path, target_id: str, today: date) -> tuple[Path, str]:
    """不可变证据文件命名：同一天多次修订生成 -r2/-r3 新文件，绝不覆盖当前活跃规律仍指向的旧证据。"""
    ev_dir = watch_root / PATTERNS_DIR / EVIDENCE_DIR
    base = f"{target_id}-{today:%Y%m%d}"
    cand = ev_dir / f"{base}.json"
    if not cand.exists():
        return cand, f"{PATTERNS_DIR}/{EVIDENCE_DIR}/{cand.name}"
    rev = 2
    while True:
        cand = ev_dir / f"{base}-r{rev}.json"
        if not cand.exists():
            return cand, f"{PATTERNS_DIR}/{EVIDENCE_DIR}/{cand.name}"
        rev += 1


def _prepare_archive_append(existing: str, entry: PatternEntry, today: date, reason: str) -> tuple[str, bool]:
    """幂等拼接归档文本：若相同规律渲染块已在归档中，不重复追加。"""
    rendered = entry.render()
    if not existing:
        existing = f"# 行为规律归档（{today:%Y-%m}）\n"
    if rendered in existing:
        return existing, False
    stamp = f"\n\n<!-- archived {today.isoformat()} reason={reason} -->\n"
    return existing.rstrip() + stamp + rendered + "\n", True


def prune_old_evidence(
    watch_root: Path,
    today: date,
    keep_days: int = EVIDENCE_KEEP_DAYS,
    *,
    protected_refs: Sequence[str] = (),
) -> int:
    """清理超期统计底表：仅限系统生成命名且保护当前活跃规律仍引用的文件。"""
    ev_dir = watch_root / PATTERNS_DIR / EVIDENCE_DIR
    if not ev_dir.is_dir():
        return 0
    protected_names = {Path(ref).name for ref in protected_refs if ref}
    cutoff = today - timedelta(days=keep_days)
    removed = 0
    for path in ev_dir.glob("*.json"):
        m = _EVIDENCE_FILENAME_RE.fullmatch(path.name)
        if not m or path.name in protected_names:
            continue
        ds = m.group(1)
        try:
            file_day = date(int(ds[:4]), int(ds[4:6]), int(ds[6:8]))
        except ValueError:
            continue
        if file_day < cutoff:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def _resolve_txn_target(watch_root: Path, rel: object) -> Path | None:
    """将事务条目中的受限相对路径解析并校验在 watch_root 允许集合内，拒绝绝对路径、穿越与 symlink。"""
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        return None
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    allowed = (
        rel == PATTERNS_FILE
        or rel == f"{PATTERNS_DIR}/{PATTERNS_NEXT_ID_FILE}"
        or bool(_TXN_ARCHIVE_REL_RE.fullmatch(rel))
        or bool(_TXN_EVIDENCE_REL_RE.fullmatch(rel))
    )
    if not allowed:
        return None
    root_resolved = watch_root.resolve()
    cur = root_resolved
    for part in parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                return None
        except OSError:
            return None
    try:
        resolved = cur.resolve()
    except OSError:
        return None
    if not _is_within(resolved, root_resolved):
        return None
    return resolved


def _recover_pending_txn(watch_root: Path) -> str | None:
    """检查并恢复未完成的历史跨文件提交事务：先全量校验边界/摘要/三态，遇未知人工编辑状态立刻冻结。"""
    txn_path = watch_root / PATTERNS_TXN_FILE
    if not txn_path.is_file():
        return None
    try:
        txn = json.loads(txn_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return f"存在损坏的未决提交事务日志 {PATTERNS_TXN_FILE}（{error}），拒绝覆盖"

    if not isinstance(txn, dict) or txn.get("version") != _TXN_VERSION:
        return f"未决提交事务日志 {PATTERNS_TXN_FILE} 版本不受支持或结构非法，已冻结覆盖"
    raw_entries = txn.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        return f"未决提交事务日志 {PATTERNS_TXN_FILE} 缺少有效 entries，已冻结覆盖"

    # 1. 全量预校验所有目标路径、备份摘要与当前磁盘三态（在修改任何文件之前完成）
    validated: list[tuple[str, Path, str | None, str, bytes | None, str | None]] = []
    seen_rels: set[str] = set()
    for item in raw_entries:
        if not isinstance(item, dict):
            return f"未决提交事务日志 {PATTERNS_TXN_FILE} 条目格式损坏，已冻结覆盖"
        rel = item.get("rel")
        target = _resolve_txn_target(watch_root, rel)
        if target is None or not isinstance(rel, str) or rel in seen_rels:
            return f"未决提交事务日志包含越界或重复目标（{rel!r}），已冻结覆盖"
        seen_rels.add(rel)

        before_sha = item.get("before_sha256")
        after_sha = item.get("after_sha256")
        before_b64 = item.get("before_b64")
        if not isinstance(after_sha, str) or not _SHA256_RE.fullmatch(after_sha):
            return f"未决提交事务日志 {rel} 缺少合法 after_sha256，已冻结覆盖"
        if before_sha is None:
            if before_b64 is not None:
                return f"未决提交事务日志 {rel} 备份字段矛盾，已冻结覆盖"
            before_bytes: bytes | None = None
        else:
            if not isinstance(before_sha, str) or not _SHA256_RE.fullmatch(before_sha):
                return f"未决提交事务日志 {rel} 缺少合法 before_sha256，已冻结覆盖"
            if not isinstance(before_b64, str):
                return f"未决提交事务日志 {rel} 缺少合法 before_b64，已冻结覆盖"
            try:
                before_bytes = base64.b64decode(before_b64.encode("ascii"), validate=True)
            except (ValueError, UnicodeEncodeError) as error:
                return f"未决提交事务日志 {rel} 备份解码失败（{error}），已冻结覆盖"
            if hashlib.sha256(before_bytes).hexdigest() != before_sha:
                return f"未决提交事务日志 {rel} 备份摘要校验不匹配，已冻结覆盖"

        try:
            if target.is_symlink():
                return f"事务恢复目标 {rel} 为符号链接，已冻结覆盖"
            if target.exists():
                if not target.is_file():
                    return f"事务恢复目标 {rel} 不是常规文件，已冻结覆盖"
                cur_sha: str | None = hashlib.sha256(target.read_bytes()).hexdigest()
            else:
                cur_sha = None
        except OSError as error:
            return f"读取事务恢复目标 {rel} 当前状态失败（{error}），已冻结覆盖"

        if cur_sha != before_sha and cur_sha != after_sha:
            return f"检测到 {rel} 处于事务外的第三种状态（可能含后续人工编辑），已冻结事务恢复以防覆盖"

        validated.append((rel, target, before_sha, after_sha, before_bytes, cur_sha))

    if PATTERNS_FILE not in seen_rels:
        return f"未决提交事务日志 {PATTERNS_TXN_FILE} 缺少主文件 {PATTERNS_FILE}，已冻结覆盖"

    # 2. 全局三态判定：全部已在 after 态则前滚清理；主文件在 after 但辅助文件退回则冻结；否则回滚已写入的辅助文件
    all_after = all(cur_sha == after_sha for _, _, _, after_sha, _, cur_sha in validated)
    if all_after:
        try:
            txn_path.unlink()
            _fsync_dir(txn_path.parent)
        except OSError as error:
            return f"清理已完成事务日志失败：{error}"
        return None

    main_entry = next(entry for entry in validated if entry[0] == PATTERNS_FILE)
    _, _, main_before, main_after, _, main_cur = main_entry
    if main_cur == main_after and main_before != main_after:
        return "检测到主文件已处于提交后状态但部分关联文件不一致，已冻结事务恢复以防破坏一致性"

    failures: list[str] = []
    for rel, target, before_sha, after_sha, before_bytes, cur_sha in reversed(validated):
        if cur_sha == before_sha:
            continue
        if cur_sha != after_sha:
            failures.append(f"{rel}: 非预期状态")
            continue
        try:
            if before_bytes is None:
                if target.exists():
                    target.unlink()
                    _fsync_dir(target.parent)
            else:
                _atomic_write_bytes(target, before_bytes)
        except OSError as error:
            failures.append(f"{rel}: {error}")

    if failures:
        return f"历史未决事务回滚失败（{'; '.join(failures)}），已冻结覆盖以保护一致性"
    try:
        txn_path.unlink()
        _fsync_dir(txn_path.parent)
    except OSError as error:
        return f"历史事务回滚后清理日志失败：{error}"
    return None


def commit_pattern(
    watch_root: Path,
    today: date,
    payload: Mapping[str, object],
) -> tuple[bool, str, list[str], str]:
    """在互斥锁、预写事务日志与回滚保护下校验并提交单条行为规律，返回 (ok, message, changed_rels, pattern_id)。"""
    watch_root.mkdir(parents=True, exist_ok=True)
    lock_path = watch_root / PATTERNS_LOCK_FILE
    proc_lock = _get_commit_lock(watch_root)
    with proc_lock, lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            return _commit_pattern_locked(watch_root, today, payload)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _commit_pattern_locked(
    watch_root: Path,
    today: date,
    payload: Mapping[str, object],
) -> tuple[bool, str, list[str], str]:
    if rec_err := _recover_pending_txn(watch_root):
        return False, rec_err, [], ""

    patterns_path = watch_root / PATTERNS_FILE
    try:
        existing_text = patterns_path.read_text(encoding="utf-8") if patterns_path.is_file() else ""
    except (OSError, UnicodeDecodeError) as error:
        return False, f"读取已有 watch/patterns.md 失败（{error}），拒绝覆盖", [], ""

    active, parse_errors = parse_patterns_strict(existing_text)
    if parse_errors:
        return (
            False,
            f"已有 watch/patterns.md 存在非结构化或损坏内容，拒绝覆盖（{parse_errors[0]}）",
            [],
            "",
        )

    arch_dir = watch_root / PATTERNS_DIR
    active_ids = {item.id for item in active}

    raw_id = str(payload.get("pattern_id") or "").strip().upper()
    allocated_new_num: int | None = None
    if raw_id:
        if not re.fullmatch(r"P\d{3,}", raw_id):
            return False, f"pattern_id 格式无效（应如 P001）：{raw_id}", [], ""
        if raw_id not in active_ids:
            return (
                False,
                f"修订目标 {raw_id} 不在当前活跃规律中（禁止指定未知或已归档 ID；新增请留空由系统分配）",
                [],
                "",
            )
        target_id = raw_id
    else:
        target_id, id_err = _next_pattern_id(active, arch_dir)
        if target_id is None:
            return False, id_err or "无法分配新规律编号", [], ""
        allocated_new_num = int(target_id[1:])

    title = _clean_field(payload.get("title"), 60)
    status = _clean_field(payload.get("status"), 16)
    kind = _clean_field(payload.get("kind"), 20) or "行为关联"
    recheck = _clean_field(payload.get("recheck"), 16)
    scope = _clean_field(payload.get("scope"), 100)
    evidence = _clean_field(payload.get("evidence"), 260)
    limits = _clean_field(payload.get("limits"), 160)
    counterexample = _clean_field(payload.get("counterexample"), 160)
    alternatives = _clean_field(payload.get("alternatives"), 180)
    impact = _clean_field(payload.get("impact"), 160)
    next_check = _clean_field(payload.get("next_check"), 160)

    if status not in _STATUS_SET:
        return False, f"status 必须是 {'/'.join(VALID_STATUSES)} 之一，收到：{status}", [], ""
    if not _DATE_RE.fullmatch(recheck):
        return False, f"recheck 必须是 YYYY-MM-DD 日期，收到：{recheck}", [], ""
    try:
        _ = date.fromisoformat(recheck)
    except ValueError:
        return False, f"recheck 不是合法日历日期：{recheck}", [], ""

    missing = [
        name for name, val in (
            ("title", title),
            ("kind", kind),
            ("scope", scope),
            ("evidence", evidence),
            ("limits", limits),
            ("counterexample", counterexample),
            ("alternatives", alternatives),
            ("impact", impact),
            ("next_check", next_check),
        ) if not val
    ]
    if missing:
        return False, f"缺少必填字段：{', '.join(missing)}", [], ""

    retire_id = str(payload.get("retire_id") or "").strip().upper()
    retire_reason = _clean_field(payload.get("retire_reason") or "retired", 60)
    if retire_id:
        if retire_id == target_id:
            return False, f"retire_id 不能与当前修订目标 {target_id} 相同", [], ""
        if retire_id not in active_ids:
            return False, f"retire_id {retire_id} 不在当前活跃规律中", [], ""

    # 校验并准备不可变精简统计底表（绝不覆写既有证据）
    evidence_ref = ""
    raw_ev = payload.get("evidence_summary")
    ev_text: str | None = None
    ev_path: Path | None = None
    if raw_ev is not None:
        if not isinstance(raw_ev, Mapping):
            return False, "evidence_summary 必须是 JSON 对象（仅放汇总统计口径，不放聊天或定位原文）", [], ""
        ev_text = json.dumps(raw_ev, ensure_ascii=False, indent=2)
        ev_bytes = ev_text.encode("utf-8")
        if len(ev_bytes) > MAX_EVIDENCE_BYTES:
            return False, f"evidence_summary 超出 32KB 上限（当前 {len(ev_bytes)} 字节），请只保留汇总统计", [], ""
        ev_path, evidence_ref = _next_evidence_path(watch_root, target_id, today)
    else:
        for old in active:
            if old.id == target_id and old.evidence_ref:
                evidence_ref = old.evidence_ref
                break

    entry = PatternEntry(
        id=target_id,
        title=title,
        status=status,
        kind=kind,
        updated=today.isoformat(),
        recheck=recheck,
        scope=scope,
        evidence=evidence,
        limits=limits,
        counterexample=counterexample,
        alternatives=alternatives,
        impact=impact,
        next_check=next_check,
        evidence_ref=evidence_ref,
    )
    rendered_entry = entry.render()
    if len(rendered_entry) > MAX_PATTERN_CHARS:
        return (
            False,
            f"单条规律超长（{len(rendered_entry)} > {MAX_PATTERN_CHARS} 字符），请压缩各字段表述后重新提交",
            [],
            "",
        )

    retired_entries: list[tuple[PatternEntry, str]] = []
    new_active: list[PatternEntry] = []
    replaced = False
    for old in active:
        if retire_id and old.id == retire_id:
            retired_entries.append((old, retire_reason))
            continue
        if old.id == target_id:
            new_active.append(entry)
            replaced = True
        else:
            new_active.append(old)
    if not replaced:
        new_active.append(entry)

    # 容量检查：满额时仅允许自动清理已超 30 天无增量的候选条目，绝不静默删有效旧规律
    if len(new_active) > MAX_ACTIVE_PATTERNS:
        stale_cutoff = (today - timedelta(days=30)).isoformat()
        need_drop = len(new_active) - MAX_ACTIVE_PATTERNS
        kept: list[PatternEntry] = []
        for item in new_active:
            if (
                need_drop > 0
                and item.id != target_id
                and item.status == "候选"
                and item.updated
                and item.updated < stale_cutoff
            ):
                retired_entries.append((item, "stale_candidate_30d"))
                need_drop -= 1
            else:
                kept.append(item)
        new_active = kept

    if len(new_active) > MAX_ACTIVE_PATTERNS:
        return (
            False,
            (
                f"活跃规律已达上限（{MAX_ACTIVE_PATTERNS} 条）且无过期候选可自动归档；"
                "请修订已有条、传 retire_id 归档失效旧条，或调用 finish_study(no_change)"
            ),
            [],
            "",
        )

    doc = render_patterns_doc(new_active)
    if len(doc) > MAX_PATTERNS_DOC_CHARS:
        return (
            False,
            f"patterns.md 总长超限（{len(doc)} > {MAX_PATTERNS_DOC_CHARS} 字符），请精简或传 retire_id 归档旧条",
            [],
            "",
        )

    # 写入前强制往返自检：确保生成的 patterns.md 自身可通过严格解析且条目集合一致
    rt_entries, rt_errors = parse_patterns_strict(doc)
    if rt_errors or [item.id for item in rt_entries] != [item.id for item in new_active]:
        detail = rt_errors[0] if rt_errors else "往返解析后的条目集合与预期不一致"
        return False, f"生成文档未通过严格往返自检，拒绝写入（{detail}）", [], ""

    arch_path = arch_dir / f"archive-{today:%Y-%m}.md"
    arch_rel = f"watch/{PATTERNS_DIR}/archive-{today:%Y-%m}.md"
    arch_new_text: str | None = None
    if retired_entries:
        try:
            cur_arch = arch_path.read_text(encoding="utf-8") if arch_path.is_file() else ""
        except (OSError, UnicodeDecodeError) as error:
            return False, f"读取归档文件 {arch_path.name} 失败（{error}），拒绝提交", [], ""
        arch_changed = False
        for r_entry, r_reason in retired_entries:
            cur_arch, added = _prepare_archive_append(cur_arch, r_entry, today, r_reason)
            if added:
                arch_changed = True
        if arch_changed:
            arch_new_text = cur_arch

    # 准备所有待写文件及受限相对路径事务记录（txn v2）
    staged_writes: list[tuple[str, Path, bytes, str]] = []
    if ev_path is not None and ev_text is not None:
        ev_txn_rel = f"{PATTERNS_DIR}/{EVIDENCE_DIR}/{ev_path.name}"
        staged_writes.append((ev_txn_rel, ev_path, ev_text.encode("utf-8"), f"watch/{ev_txn_rel}"))
    if arch_new_text is not None:
        arch_txn_rel = f"{PATTERNS_DIR}/archive-{today:%Y-%m}.md"
        staged_writes.append((arch_txn_rel, arch_path, arch_new_text.encode("utf-8"), arch_rel))
    if allocated_new_num is not None:
        counter_txn_rel = f"{PATTERNS_DIR}/{PATTERNS_NEXT_ID_FILE}"
        counter_path = arch_dir / PATTERNS_NEXT_ID_FILE
        staged_writes.append((counter_txn_rel, counter_path, f"{allocated_new_num + 1}\n".encode("utf-8"), ""))
    staged_writes.append((PATTERNS_FILE, patterns_path, doc.encode("utf-8"), f"watch/{PATTERNS_FILE}"))

    backups: list[tuple[str, Path, bytes | None, bytes]] = []
    for txn_rel, path, after_bytes, _ in staged_writes:
        resolved_target = _resolve_txn_target(watch_root, txn_rel)
        if resolved_target is None:
            return False, f"待写目标 {txn_rel} 越出受限事务边界，拒绝提交", [], ""
        try:
            raw_b = resolved_target.read_bytes() if resolved_target.is_file() else None
        except OSError as error:
            return False, f"备份待改文件 {path.name} 失败（{error}）", [], ""
        backups.append((txn_rel, resolved_target, raw_b, after_bytes))

    txn_path = watch_root / PATTERNS_TXN_FILE
    txn_record = {
        "version": _TXN_VERSION,
        "entries": [
            {
                "rel": txn_rel,
                "before_sha256": hashlib.sha256(b_bytes).hexdigest() if b_bytes is not None else None,
                "after_sha256": hashlib.sha256(after_bytes).hexdigest(),
                "before_b64": base64.b64encode(b_bytes).decode("ascii") if b_bytes is not None else None,
            }
            for txn_rel, _, b_bytes, after_bytes in backups
        ],
    }
    try:
        _atomic_write(txn_path, json.dumps(txn_record, ensure_ascii=False))
    except OSError as error:
        return False, f"写入事务日志失败（{error}）", [], ""

    written: list[tuple[Path, bytes | None]] = []
    changed: list[str] = []
    try:
        for (_, _, after_bytes, rel), (_, target_path, b_bytes, _) in zip(staged_writes, backups, strict=True):
            _atomic_write_bytes(target_path, after_bytes)
            written.append((target_path, b_bytes))
            if rel:
                changed.append(rel)
    except Exception as error:
        rollback_failures: list[str] = []
        for b_path, b_bytes in reversed(written):
            try:
                if b_bytes is None:
                    if b_path.exists():
                        b_path.unlink()
                        _fsync_dir(b_path.parent)
                else:
                    _atomic_write_bytes(b_path, b_bytes)
            except OSError as rb_err:
                logger.exception("[watch/study] 回滚文件失败：%s", b_path)
                rollback_failures.append(f"{b_path.name}: {rb_err}")

        if rollback_failures:
            return (
                False,
                (
                    f"写入失败（{type(error).__name__}: {error}）且回滚未完成"
                    f"（{'; '.join(rollback_failures)}），已保留事务日志并冻结覆盖"
                ),
                [],
                "",
            )
        try:
            txn_path.unlink()
            _fsync_dir(txn_path.parent)
        except OSError as unlink_err:
            return (
                False,
                f"写入失败后文件已回滚，但清理事务日志失败（{unlink_err}），已冻结后续覆盖",
                [],
                "",
            )
        return False, f"写入失败并已回滚（{type(error).__name__}: {error}）", [], ""

    try:
        if txn_path.exists():
            txn_path.unlink()
            _fsync_dir(txn_path.parent)
    except OSError:
        logger.warning("[watch/study] 提交已成功但清理事务日志 %s 失败", txn_path)

    protected_refs = [item.evidence_ref for item in new_active if item.evidence_ref]
    try:
        prune_old_evidence(watch_root, today, protected_refs=protected_refs)
    except OSError as prune_err:
        logger.warning("[watch/study] 清理超期证据失败（不影响已提交规律）：%s", prune_err)
    return True, f"已提交 {target_id}（{title}，状态：{status}），当前活跃 {len(new_active)} 条。", sorted(set(changed)), target_id


def _fit_text(text: str, max_chars: int, suffix: str = "\n…[truncated]") -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if len(suffix) >= max_chars:
        return text[:max_chars]
    return text[: max_chars - len(suffix)] + suffix


def _study_read(
    workspace_root: Path,
    raw_path: object,
    offset: object = 0,
    limit: object = 100,
    max_chars: int = 2400,
    *,
    deadline: float | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    """有界流式只读读取工作区 watch/ 或 memory/ 下非敏感文件，严格限制单行读取字节、返回字符与截止时间。"""
    if (cancel_event is not None and cancel_event.is_set()) or (deadline is not None and time.monotonic() >= deadline):
        raise TimeoutError("study_read deadline exceeded")
    text_path = str(raw_path or "").strip()
    if not text_path:
        return _fit_text("ERROR: path 不能为空", max_chars)
    if _is_forbidden_path(text_path):
        return _fit_text("ERROR: 路径命中敏感/红线黑名单，禁止读取", max_chars)
    ws = workspace_root.resolve()
    cand = Path(text_path)
    resolved = cand.resolve() if cand.is_absolute() else (ws / cand).resolve()
    allowed_roots = tuple(
        root
        for name in ("watch", "memory")
        if (root := _resolve_authorized_dir(ws, name)) is not None
    )
    if not allowed_roots or not any(_is_within(resolved, root) for root in allowed_roots):
        return _fit_text(f"ERROR: 仅允许读取工作区 watch/ 与 memory/ 下的文件：{text_path}", max_chars)
    if _is_forbidden_path(str(resolved)):
        return _fit_text("ERROR: 路径命中敏感/红线黑名单，禁止读取", max_chars)
    if not resolved.is_file():
        return _fit_text(f"ERROR: 文件不存在：{text_path}", max_chars)

    try:
        off = max(0, int(cast(int | str, offset or 0)))
    except (TypeError, ValueError):
        off = 0
    try:
        lim = min(200, max(1, int(cast(int | str, limit or 100))))
    except (TypeError, ValueError):
        lim = 100

    # 有界 readline() 读取：即使遇到 2MiB+ 无换行超长行也绝不一次性读爆内存，并响应截止时间/取消
    scanned_bytes = 0
    selected: list[str] = []
    line_no = 0
    reached_eof = True
    try:
        with resolved.open("rb") as handle:
            head = handle.read(1024)
            if b"\0" in head:
                return _fit_text("ERROR: 二进制文件请用 study_python 只读查询", max_chars)
            handle.seek(0)
            while True:
                if (cancel_event is not None and cancel_event.is_set()) or (
                    deadline is not None and time.monotonic() >= deadline
                ):
                    raise TimeoutError("study_read deadline exceeded")
                remaining_scan = MAX_READ_SCAN_BYTES - scanned_bytes
                if remaining_scan <= 0:
                    reached_eof = False
                    break
                raw_line = handle.readline(remaining_scan + 1)
                if not raw_line:
                    break
                scanned_bytes += len(raw_line)
                over_scan = scanned_bytes > MAX_READ_SCAN_BYTES
                if over_scan:
                    raw_line = raw_line[: max(0, len(raw_line) - (scanned_bytes - MAX_READ_SCAN_BYTES))]
                    reached_eof = False
                line_no += 1
                if line_no > off and len(selected) < lim:
                    decoded = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                    if len(decoded) > max_chars:
                        decoded = decoded[:max_chars] + "…"
                    selected.append(f"{line_no}→{decoded}")
                if over_scan or len(selected) >= lim:
                    if len(selected) >= lim and handle.read(1):
                        reached_eof = False
                    break
    except OSError as error:
        return _fit_text(f"ERROR: 读取失败：{error}", max_chars)

    rel = resolved.relative_to(ws)
    end_line = off + len(selected)
    total_tag = str(line_no) if reached_eof else f"{line_no}+"
    header = f"[{rel} lines {off + 1}-{end_line} / {total_tag}]\n"
    body = "\n".join(selected)
    return _fit_text(header + body, max_chars)


def _read_bounded_stream(stream: object, max_bytes: int, on_overflow: Callable[[], None] | None = None) -> tuple[bytes, bool]:
    buf = bytearray()
    truncated = False
    reader = getattr(stream, "read")
    while True:
        chunk = reader(4096)
        if not chunk:
            break
        remaining = max_bytes - len(buf)
        if remaining > 0:
            buf.extend(chunk[:remaining])
        if len(chunk) > remaining:
            truncated = True
            if on_overflow is not None:
                on_overflow()
            break
    return bytes(buf), truncated


def _kill_proc_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _study_python(
    workspace_root: Path,
    code: object,
    *,
    timeout_s: float = 20.0,
    max_chars: int = 2400,
    memory_bytes: int = 512 * 1024 * 1024,
    snapshot_mgr: _StudySnapshotManager | None = None,
    deadline: float | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    """在 OS 级隔离（unshare -r -n + Landlock ABI>=4 + seccomp-bpf + RLIMIT）子进程内执行只读 Python 统计脚本。"""
    src = str(code or "").strip()
    if not src:
        return _fit_text("ERROR: code 不能为空", max_chars)
    effective_deadline = time.monotonic() + timeout_s
    if deadline is not None:
        effective_deadline = min(effective_deadline, deadline)
    if (cancel_event is not None and cancel_event.is_set()) or effective_deadline - time.monotonic() <= 0.05:
        return _fit_text("ERROR: 剩余墙钟时间不足，跳过 Python 执行。", max_chars)

    sandbox_ok, sandbox_reason = probe_python_sandbox()
    if not sandbox_ok:
        return _fit_text(f"ERROR: 当前环境缺少 OS 级隔离（{sandbox_reason}），已关闭 study_python。", max_chars)

    unshare_bin = shutil.which("unshare")
    if not unshare_bin:
        return _fit_text("ERROR: 找不到 unshare，已关闭 study_python。", max_chars)

    ws = workspace_root.resolve()
    sys_dirs, ws_list_dirs, ro_files, db_sources = _build_readonly_whitelist(ws)
    owned_mgr: _StudySnapshotManager | None = None
    if snapshot_mgr is None and db_sources:
        owned_mgr = _StudySnapshotManager()
        active_mgr: _StudySnapshotManager | None = owned_mgr
    else:
        active_mgr = snapshot_mgr

    try:
        db_snapshots = (
            active_mgr.get_snapshots(db_sources, deadline=effective_deadline, cancel_event=cancel_event)
            if (active_mgr is not None and db_sources)
            else {}
        )
        rem_proc_s = effective_deadline - time.monotonic()
        if (cancel_event is not None and cancel_event.is_set()) or rem_proc_s <= 0.05:
            return _fit_text("ERROR: 快照准备后剩余墙钟时间不足，中止 Python 执行。", max_chars)
        payload = json.dumps(
            {
                "workspace": str(ws),
                "sys_dirs": sys_dirs,
                "ws_list_dirs": ws_list_dirs,
                "ro_files": ro_files,
                "db_snapshots": db_snapshots,
                "code": src,
                "cpu_seconds": max(1, int(rem_proc_s)),
                "mem_bytes": memory_bytes,
            },
            ensure_ascii=False,
        ).encode("utf-8")

        clean_env = {
            "PATH": "/usr/bin:/bin",
            "PYTHONUTF8": "1",
            "LC_ALL": "C.UTF-8",
        }
        max_stdout_bytes = max(16_384, max_chars * 4)
        max_stderr_bytes = 8_192

        try:
            proc = subprocess.Popen(
                [unshare_bin, "-r", "-n", sys.executable, "-I", "-c", _SANDBOX_RUNNER],
                cwd="/",
                env=clean_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as error:
            return _fit_text(f"ERROR: 无法启动隔离分析子进程：{error}", max_chars)

        stdout_holder: list[tuple[bytes, bool]] = [(b"", False)]
        stderr_holder: list[tuple[bytes, bool]] = [(b"", False)]
        overflow_killed = threading.Event()

        def _on_stdout_overflow() -> None:
            overflow_killed.set()
            _kill_proc_group(proc)

        def _drain(stream: object, cap: int, holder: list[tuple[bytes, bool]], cb: Callable[[], None] | None) -> None:
            try:
                holder[0] = _read_bounded_stream(stream, cap, cb)
            except OSError:
                pass

        t_out = threading.Thread(target=_drain, args=(proc.stdout, max_stdout_bytes, stdout_holder, _on_stdout_overflow), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, max_stderr_bytes, stderr_holder, None), daemon=True)
        t_out.start()
        t_err.start()

        try:
            assert proc.stdin is not None
            try:
                proc.stdin.write(payload)
                proc.stdin.close()
            except BrokenPipeError:
                pass
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise subprocess.TimeoutExpired(cmd="study_python", timeout=timeout_s)
                rem = effective_deadline - time.monotonic()
                if rem <= 0:
                    raise subprocess.TimeoutExpired(cmd="study_python", timeout=timeout_s)
                try:
                    proc.wait(timeout=min(0.05, rem))
                    break
                except subprocess.TimeoutExpired:
                    continue
        except subprocess.TimeoutExpired:
            _kill_proc_group(proc)
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            return _fit_text(f"ERROR: 脚本超时（>{timeout_s:.1f}s），请缩小扫描范围或加 SQL LIMIT。", max_chars)
        finally:
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()

        raw_out, out_trunc = stdout_holder[0]
        raw_err, _ = stderr_holder[0]
        out_text = raw_out.decode("utf-8", "replace").strip()
        err_text = raw_err.decode("utf-8", "replace").strip()

        if overflow_killed.is_set() and out_text:
            return _fit_text(out_text, max_chars, suffix="\n…[truncated: 输出超出上限已中止，请仅打印聚合统计]")

        if proc.returncode != 0:
            err_lines = [line.strip() for line in err_text.splitlines() if line.strip()]
            brief = " | ".join(err_lines[-3:]) if err_lines else f"exit_code={proc.returncode}"
            return _fit_text(f"ERROR ({proc.returncode}): {brief}", max_chars)

        if not out_text:
            return _fit_text("OK (no stdout)", max_chars)
        if out_trunc or len(out_text) > max_chars:
            return _fit_text(out_text, max_chars, suffix="\n…[truncated: 请仅打印精炼聚合表与统计值]")
        return out_text
    except TimeoutError:
        return _fit_text("ERROR: 快照或执行达到墙钟截止时间已中止。", max_chars)
    finally:
        if owned_mgr is not None:
            try:
                owned_mgr.close()
            except OSError:
                pass


def _tool_def(name: str, description: str, properties: Mapping[str, object], required: Sequence[str] = ()) -> Mapping[str, object]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": dict(properties),
                "required": list(required),
            },
        },
    }


STUDY_READ_TOOL = _tool_def(
    "study_read",
    "只读分页读取工作区 watch/ 或 memory/ 下的非敏感文本文件。",
    {
        "path": {"type": "string", "description": "相对工作区或绝对路径（限 watch/ 与 memory/ 非敏感文件）"},
        "offset": {"type": "integer", "description": "起始行号（0-based），默认 0"},
        "limit": {"type": "integer", "description": "读取行数，最多 200，默认 100"},
    },
    ("path",),
)

STUDY_PYTHON_TOOL = _tool_def(
    "study_python",
    "在 OS 级无网只读隔离沙箱（unshare+Landlock+seccomp+RLIMIT）中执行 Python 3 统计脚本，读取白名单只读数据源与一致性 SQLite 快照计算对照组、分位数与反例。请仅打印精炼聚合表。",
    {
        "code": {"type": "string", "description": "只读 Python 3 脚本（内置变量 WORKSPACE 指向工作区根目录，plugin-data SQLite 自动路由至一致性只读快照）"},
    },
    ("code",),
)

SUBMIT_PATTERN_TOOL = _tool_def(
    "submit_pattern",
    "校验并原子提交 1 条新增或修订的行为规律到 watch/patterns.md（每轮最多 1 条）。",
    {
        "pattern_id": {"type": "string", "description": "修订已有活跃规律时填如 P001；新增留空由系统分配"},
        "title": {"type": "string", "description": "简短标题（≤60字）"},
        "status": {"type": "string", "enum": list(VALID_STATUSES)},
        "kind": {"type": "string", "description": "类型，如 行为关联 / 时间分布 / 测量校准 / 策略分化"},
        "recheck": {"type": "string", "description": "下次复验日期 YYYY-MM-DD"},
        "scope": {"type": "string", "description": "适用情境与边界"},
        "evidence": {"type": "string", "description": "观察窗口、独立样本量 n、对照组与核心数字"},
        "limits": {"type": "string", "description": "数据缺口、采样粒度或口径限制"},
        "counterexample": {"type": "string", "description": "最强反例（必须诚实填写，无则说明核查范围）"},
        "alternatives": {"type": "string", "description": "至少 2 个竞争解释及区分方式"},
        "impact": {"type": "string", "description": "可改变的未来判断或陪伴方式（不得制造无缘由推送）"},
        "next_check": {"type": "string", "description": "下一次可证伪验证方案"},
        "evidence_summary": {"type": "object", "description": "可选：精简 JSON 统计底表（≤32KB，仅存口径与汇总，严禁放聊天/定位原文）"},
        "retire_id": {"type": "string", "description": "可选：若需归档某条失效/被替代的活跃旧规律，填其 ID 如 P002"},
        "retire_reason": {"type": "string", "description": "归档理由"},
    },
    ("title", "status", "recheck", "scope", "evidence", "limits", "counterexample", "alternatives", "impact", "next_check"),
)

FINISH_STUDY_TOOL = _tool_def(
    "finish_study",
    "以无变化（no_change）或证据不足（inconclusive）合法结束本轮研究，不改 patterns.md。",
    {
        "outcome": {"type": "string", "enum": ["no_change", "inconclusive"]},
        "summary": {"type": "string", "description": "简明说明核查了什么、为何无增量或证据不足"},
    },
    ("outcome", "summary"),
)

STUDY_TOOLS: tuple[Mapping[str, object], ...] = (
    STUDY_READ_TOOL,
    STUDY_PYTHON_TOOL,
    SUBMIT_PATTERN_TOOL,
    FINISH_STUDY_TOOL,
)
STUDY_TOOLS_NO_PYTHON: tuple[Mapping[str, object], ...] = (
    STUDY_READ_TOOL,
    SUBMIT_PATTERN_TOOL,
    FINISH_STUDY_TOOL,
)
FINALIZE_TOOLS: tuple[Mapping[str, object], ...] = (
    SUBMIT_PATTERN_TOOL,
    FINISH_STUDY_TOOL,
)


def build_data_inventory(workspace_root: Path) -> str:
    """扫描当前工作区可用的白名单只读历史数据源，避免硬编码特定用户的私人应用或路径。"""
    ws = workspace_root.resolve()
    lines: list[str] = [f"工作区根目录（只读，Python 中可用 `WORKSPACE` 变量）：`{ws}`"]
    watch_dir = _resolve_authorized_dir(ws, "watch")
    memory_dir = _resolve_authorized_dir(ws, "memory")
    topics_dir = _resolve_authorized_dir(memory_dir, "topics") if memory_dir is not None else None
    pd_dir = _resolve_authorized_dir(ws, "plugin-data")
    if watch_dir is not None:
        for label, sub, glob_pat in (
            ("月度时间线", "timeline", "*.md"),
            ("每日见闻日志", "journal", "*.md"),
            ("原始事件流", "events", "*.jsonl"),
        ):
            d = _resolve_authorized_dir(watch_dir, sub)
            if d is not None:
                files = sorted(d.glob(glob_pat))
                if files:
                    span = f"{files[0].name} .. {files[-1].name}" if len(files) > 1 else files[0].name
                    lines.append(f"- `watch/{sub}/`（{label}）：{len(files)} 个文件（{span}）")
        if (watch_dir / "archive.md").is_file() and _is_within((watch_dir / "archive.md").resolve(), watch_dir):
            lines.append("- `watch/archive.md`：历史已结账押注与提醒记录")
    if topics_dir is not None:
        topics = sorted(
            p.name
            for p in topics_dir.glob("*.md")
            if p.is_file() and _is_within(p.resolve(), topics_dir) and not _is_forbidden_path(p.name)
        )
        if topics:
            lines.append(f"- `memory/topics/`：{len(topics)} 份专题（{', '.join(topics[:12])}{'…' if len(topics) > 12 else ''}）")
    if pd_dir is not None:
        dbs: list[str] = []
        for db in sorted(pd_dir.glob("*/*.sqlite3")):
            rp = _is_allowed_plugin_db(db, pd_dir)
            if rp is None:
                continue
            rel = str(rp.relative_to(ws))
            dbs.append(f"`{rel}`")
        if dbs:
            lines.append(f"- `plugin-data/` 只读一致性 SQLite 快照：{', '.join(dbs[:10])}{'…' if len(dbs) > 10 else ''}")
    return "\n".join(lines)


def _encode_args(arguments: Mapping[str, object] | str) -> str:
    return arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)


def _estimate_text_tokens_conservative(text: str) -> int:
    """对中英文混合与 JSON 结构的保守 token 估算（ASCII ~1/3，非 ASCII ~4/3）。"""
    if not text:
        return 0
    ascii_count = sum(1 for ch in text if ord(ch) < 128)
    non_ascii_count = len(text) - ascii_count
    return (ascii_count + 2) // 3 + (non_ascii_count * 4 + 2) // 3


def _estimate_request_tokens(
    messages: Sequence[Mapping[str, object]],
    tools: Sequence[Mapping[str, object]],
) -> int:
    msg_text = json.dumps(messages, ensure_ascii=False)
    tools_text = json.dumps(tools, ensure_ascii=False) if tools else ""
    base = _estimate_text_tokens_conservative(msg_text) + _estimate_text_tokens_conservative(tools_text)
    return max(1, base + len(messages) * 8)


def _estimate_reply_tokens(reply: StudyReply) -> int:
    chars = [reply.content]
    for c in reply.calls:
        chars.append(c.name)
        chars.append(_encode_args(c.arguments))
    return max(1, _estimate_text_tokens_conservative("".join(chars)))


async def run_study(
    *,
    watch_root: Path,
    now: datetime,
    system_prompt: str,
    user_prompt: str,
    complete: StudyComplete,
    budget: StudyBudget = StudyBudget(),
    requested_reasoning_effort: str | None = None,
    effective_reasoning_effort: str | None = None,
    python_sandbox_probe: Callable[[], tuple[bool, str]] | None = None,
) -> StudyResult:
    """在硬预算、OS 只读禁网隔离边界与提交临界区一致性保护下跑完一轮跨源行为研究。"""
    workspace_root = watch_root.parent
    t0 = time.monotonic()
    deadline = t0 + budget.max_wall_seconds

    model_calls = 0
    query_calls = 0
    total_tool_chars = 0
    input_tokens = 0
    output_tokens = 0
    used_model = ""
    actual_effort = effective_reasoning_effort
    tool_actions: list[str] = []

    def _make_result(
        status: Literal["complete", "budget_exhausted", "timeout", "error"],
        outcome: Literal["updated", "no_change", "inconclusive", "error"],
        stop_reason: str,
        summary: str,
        *,
        changed_files: list[str] | None = None,
        pattern_ids: list[str] | None = None,
    ) -> StudyResult:
        return StudyResult(
            status=status,
            outcome=outcome,
            changed_files=changed_files or [],
            tool_actions=tool_actions,
            pattern_ids=pattern_ids or [],
            model=used_model,
            requested_reasoning_effort=requested_reasoning_effort,
            effective_reasoning_effort=actual_effort,
            model_calls=model_calls,
            query_calls=query_calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            stop_reason=stop_reason,
            summary=summary,
        )

    probe_fn = python_sandbox_probe or probe_python_sandbox
    probe_remaining = deadline - time.monotonic()
    if probe_remaining <= 0:
        return _make_result(
            "timeout",
            "inconclusive",
            "wall_timeout",
            f"沙箱环境探测前已超过 {budget.max_wall_seconds:.2f}s 墙钟上限，未改动规律本。",
        )
    try:
        async with asyncio.timeout(probe_remaining):
            python_ok, python_reason = await asyncio.to_thread(probe_fn)
    except TimeoutError:
        return _make_result(
            "timeout",
            "inconclusive",
            "wall_timeout",
            f"沙箱环境探测超过 {budget.max_wall_seconds:.2f}s 墙钟上限，未改动规律本。",
        )
    if time.monotonic() >= deadline:
        return _make_result(
            "timeout",
            "inconclusive",
            "wall_timeout",
            f"沙箱环境探测后已超过 {budget.max_wall_seconds:.2f}s 墙钟上限，未改动规律本。",
        )

    initial_user = user_prompt
    if not python_ok:
        initial_user += f"\n\n[系统说明] 当前运行环境缺少 OS 级隔离（{python_reason}），`study_python` 已关闭；请仅用 `study_read` 核查并在证据不足时以 `finish_study(inconclusive)` 结束。"

    messages: list[Mapping[str, object]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": initial_user},
    ]
    finalize_notified = False
    normal_tools = STUDY_TOOLS if python_ok else STUDY_TOOLS_NO_PYTHON
    snapshot_mgr = _StudySnapshotManager() if python_ok else None
    last_actual_msg_floor = 0

    try:
        for step in range(1, budget.max_model_calls + 1):
            remaining_wall = deadline - time.monotonic()
            if remaining_wall <= 0:
                return _make_result(
                    "timeout",
                    "inconclusive",
                    "wall_timeout",
                    f"研究执行超过 {int(budget.max_wall_seconds)}s 墙钟上限中止，未改动规律本。",
                )

            remaining_steps = budget.max_model_calls - step
            est_normal_tools = _estimate_text_tokens_conservative(json.dumps(normal_tools, ensure_ascii=False))
            est_with_normal = max(
                _estimate_request_tokens(messages, normal_tools),
                last_actual_msg_floor + est_normal_tools,
            )
            finalize_only = (
                step >= budget.max_model_calls - 1
                or query_calls >= budget.max_query_calls
                or total_tool_chars >= budget.max_total_tool_chars
                or input_tokens >= int(budget.max_input_tokens * 0.85)
                or (input_tokens + est_with_normal * 2 > budget.max_input_tokens and model_calls > 0)
            )
            if finalize_only and not finalize_notified:
                finalize_notified = True
                messages.append({
                    "role": "user",
                    "content": (
                        "[系统预算收口] 查数或 token 预算已接近上限，不再允许继续查询。请立即基于已获得的可复现数据，"
                        "调用 `submit_pattern` 提交 1 条严谨规律，或调用 `finish_study` 以 no_change/inconclusive 结束。"
                    ),
                })
            elif not finalize_only and step == max(2, budget.max_model_calls - 4):
                messages.append({
                    "role": "user",
                    "content": f"[系统提示] 剩余最多 {remaining_steps} 步模型调用，请尽快完成反例校验并收口提交。",
                })

            active_tools = FINALIZE_TOOLS if finalize_only else normal_tools
            est_active_tools = _estimate_text_tokens_conservative(json.dumps(active_tools, ensure_ascii=False))
            est_next = max(
                _estimate_request_tokens(messages, active_tools),
                last_actual_msg_floor + est_active_tools,
            )
            # 对包含首步在内的每次请求做硬输入 token 上限预检查
            if input_tokens >= budget.max_input_tokens or input_tokens + est_next > budget.max_input_tokens:
                return _make_result(
                    "budget_exhausted",
                    "inconclusive",
                    "input_token_budget",
                    f"预计超出单轮输入 token 硬预算（已用 {input_tokens} + 预计 {est_next} > {budget.max_input_tokens}），未改动规律本。",
                )

            call_timeout = min(budget.model_call_timeout_seconds, remaining_wall)
            try:
                async with asyncio.timeout(call_timeout):
                    reply = await complete(messages, active_tools, budget.max_output_tokens_per_call)
            except TimeoutError:
                if time.monotonic() >= deadline - 0.5:
                    return _make_result(
                        "timeout",
                        "inconclusive",
                        "wall_timeout",
                        f"研究执行超过 {int(budget.max_wall_seconds)}s 墙钟上限中止，未改动规律本。",
                    )
                return _make_result(
                    "timeout",
                    "inconclusive",
                    "model_call_timeout",
                    f"第 {step} 步单次模型请求超时（>{int(call_timeout)}s），未改动规律本。",
                )

            model_calls += 1
            if reply.model:
                used_model = reply.model
            if reply.reasoning_effort is not None:
                actual_effort = reply.reasoning_effort

            rep_in = (
                int(reply.usage.input_tokens)
                if reply.usage is not None and reply.usage.input_tokens is not None and reply.usage.input_tokens > 0
                else est_next
            )
            rep_out = (
                int(reply.usage.output_tokens)
                if reply.usage is not None and reply.usage.output_tokens is not None and reply.usage.output_tokens > 0
                else _estimate_reply_tokens(reply)
            )
            input_tokens += rep_in
            output_tokens += rep_out
            last_actual_msg_floor = max(last_actual_msg_floor, max(0, rep_in - est_active_tools))

            # 实际返回用量若已突破硬上限，立即终止，严禁继续执行工具或提交
            if input_tokens > budget.max_input_tokens:
                return _make_result(
                    "budget_exhausted",
                    "inconclusive",
                    "input_token_budget",
                    f"实际累计输入 token 超出硬预算（{input_tokens} > {budget.max_input_tokens}），已立即终止且未改动规律本。",
                )

            # 模型返回后立刻检查墙钟截止时间（覆盖同步阻塞返回后的文本收口与工具派发分支）
            if time.monotonic() >= deadline:
                return _make_result(
                    "timeout",
                    "inconclusive",
                    "wall_timeout",
                    f"模型返回时已超过 {budget.max_wall_seconds:.2f}s 墙钟上限中止，未改动规律本。",
                )

            if not reply.calls:
                if finalize_only:
                    return _make_result(
                        "complete",
                        "inconclusive",
                        "text_only_finalize",
                        (reply.content or "本轮未提交规律变更。")[:200],
                    )
                messages.append({"role": "assistant", "content": reply.content or "…"})
                messages.append({
                    "role": "user",
                    "content": "请调用工具继续统计分析，或调用 submit_pattern / finish_study 正式收口。",
                })
                continue

            messages.append({
                "role": "assistant",
                "content": reply.content,
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": _encode_args(call.arguments)},
                    }
                    for call in reply.calls
                ],
            })

            for call in reply.calls:
                args = call.arguments
                if isinstance(args, str):
                    raw_result = "ERROR: 参数不是合法 JSON，请修正后重试。"
                elif call.name == "study_read":
                    rem_chars = max(0, budget.max_total_tool_chars - total_tool_chars)
                    if finalize_only or query_calls >= budget.max_query_calls or rem_chars <= 0:
                        raw_result = "ERROR: 查数或输出字符配额已用尽，请直接调用 submit_pattern 或 finish_study。"
                    elif (rem_wall := deadline - time.monotonic()) <= 0:
                        return _make_result(
                            "timeout",
                            "inconclusive",
                            "wall_timeout",
                            f"研究执行超过 {budget.max_wall_seconds:.2f}s 墙钟上限中止，未改动规律本。",
                        )
                    else:
                        query_calls += 1
                        tool_actions.append("study_read")
                        call_cap = min(budget.max_tool_output_chars, rem_chars)
                        read_cancel = threading.Event()
                        try:
                            async with asyncio.timeout(rem_wall):
                                raw_result = await asyncio.to_thread(
                                    _study_read,
                                    workspace_root,
                                    args.get("path"),
                                    args.get("offset", 0),
                                    args.get("limit", 100),
                                    call_cap,
                                    deadline=deadline,
                                    cancel_event=read_cancel,
                                )
                        except TimeoutError:
                            read_cancel.set()
                            return _make_result(
                                "timeout",
                                "inconclusive",
                                "wall_timeout",
                                f"读取超过 {budget.max_wall_seconds:.2f}s 墙钟上限中止，未改动规律本。",
                            )
                        if time.monotonic() >= deadline:
                            return _make_result(
                                "timeout",
                                "inconclusive",
                                "wall_timeout",
                                f"读取返回时已超过 {budget.max_wall_seconds:.2f}s 墙钟上限中止，未改动规律本。",
                            )
                elif call.name == "study_python":
                    rem_chars = max(0, budget.max_total_tool_chars - total_tool_chars)
                    if not python_ok:
                        raw_result = f"ERROR: 当前环境缺少 OS 级隔离（{python_reason}），已关闭 study_python。"
                    elif finalize_only or query_calls >= budget.max_query_calls or rem_chars <= 0:
                        raw_result = "ERROR: 查数或输出字符配额已用尽，请直接调用 submit_pattern 或 finish_study。"
                    elif (rem_wall := deadline - time.monotonic()) <= 0.05:
                        return _make_result(
                            "timeout",
                            "inconclusive",
                            "wall_timeout",
                            f"研究执行超过 {budget.max_wall_seconds:.2f}s 墙钟上限中止，未改动规律本。",
                        )
                    else:
                        query_calls += 1
                        tool_actions.append("study_python")
                        call_cap = min(budget.max_tool_output_chars, rem_chars)
                        py_timeout = min(budget.python_timeout_seconds, rem_wall)
                        py_cancel = threading.Event()
                        try:
                            async with asyncio.timeout(rem_wall):
                                raw_result = await asyncio.to_thread(
                                    _study_python,
                                    workspace_root,
                                    args.get("code"),
                                    timeout_s=py_timeout,
                                    max_chars=call_cap,
                                    memory_bytes=budget.python_memory_bytes,
                                    snapshot_mgr=snapshot_mgr,
                                    deadline=deadline,
                                    cancel_event=py_cancel,
                                )
                        except TimeoutError:
                            py_cancel.set()
                            return _make_result(
                                "timeout",
                                "inconclusive",
                                "wall_timeout",
                                f"Python 查询超过 {budget.max_wall_seconds:.2f}s 墙钟上限中止，未改动规律本。",
                            )
                        if time.monotonic() >= deadline:
                            return _make_result(
                                "timeout",
                                "inconclusive",
                                "wall_timeout",
                                f"Python 查询返回时已超过 {budget.max_wall_seconds:.2f}s 墙钟上限中止，未改动规律本。",
                            )
                elif call.name == "submit_pattern":
                    if time.monotonic() >= deadline:
                        return _make_result(
                            "timeout",
                            "inconclusive",
                            "wall_timeout",
                            f"提交前已超过 {budget.max_wall_seconds:.2f}s 墙钟上限，未改动规律本。",
                        )
                    # 提交临界区：一旦进入磁盘提交，抗外部重复取消等待提交线程彻底落定；若内部任务自身被取消则立即传播。
                    commit_task = asyncio.create_task(asyncio.to_thread(commit_pattern, watch_root, now.date(), args))
                    cancelled_during_commit = False
                    while not commit_task.done():
                        try:
                            await asyncio.shield(commit_task)
                        except asyncio.CancelledError:
                            if commit_task.cancelled():
                                raise
                            cancelled_during_commit = True
                    ok, msg, changed_rels, pid = commit_task.result()
                    if ok:
                        tool_actions.append(f"submit_pattern:{pid}")
                        return _make_result(
                            "complete",
                            "updated",
                            "submitted_on_cancel" if cancelled_during_commit else "submitted",
                            msg,
                            changed_files=changed_rels,
                            pattern_ids=[pid],
                        )
                    if cancelled_during_commit:
                        raise asyncio.CancelledError
                    raw_result = f"ERROR: {msg}"
                elif call.name == "finish_study":
                    if time.monotonic() >= deadline:
                        return _make_result(
                            "timeout",
                            "inconclusive",
                            "wall_timeout",
                            f"收口前已超过 {budget.max_wall_seconds:.2f}s 墙钟上限中止，未改动规律本。",
                        )
                    out_kind = str(args.get("outcome") or "inconclusive")
                    if out_kind not in ("no_change", "inconclusive"):
                        out_kind = "inconclusive"
                    summary = _clean_field(args.get("summary") or "本轮无实质更新", 200)
                    tool_actions.append(f"finish_study:{out_kind}")
                    return _make_result(
                        "complete",
                        cast(Literal["no_change", "inconclusive"], out_kind),
                        out_kind,
                        summary,
                    )
                else:
                    raw_result = f"ERROR: 不允许调用未授权工具 {call.name}"

                # 统一出口硬限长：任何普通/错误/拒绝回复合计均不得突破 max_total_tool_chars
                rem_chars = max(0, budget.max_total_tool_chars - total_tool_chars)
                cap = min(budget.max_tool_output_chars, rem_chars)
                result_text = _fit_text(raw_result, cap)
                total_tool_chars += len(result_text)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result_text})

        return _make_result(
            "budget_exhausted",
            "inconclusive",
            "max_model_calls",
            f"达到最大步数（{budget.max_model_calls} 步，耗时 {round(time.monotonic() - t0, 1)}s）未提交变更。",
        )
    except Exception as error:
        logger.exception("[watch/study] 研究执行器异常")
        return _make_result(
            "error",
            "error",
            type(error).__name__,
            f"执行异常：{error}"[:200],
        )
    finally:
        if snapshot_mgr is not None:
            try:
                snapshot_mgr.close()
            except OSError as error:
                logger.warning("[watch/study] 清理 SQLite 临时快照目录失败（不影响已确认结果）：%s", error)

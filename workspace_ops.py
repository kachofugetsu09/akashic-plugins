"""Herdr 本机工作区操作：路径安全隔离的目录浏览、文件/图片只读预览与 Git 状态/Diff（全部阻塞 I/O 下放线程池，Git 采用 NUL 安全解析与字面 pathspec）。"""
from __future__ import annotations

import asyncio
import mimetypes
import os
import stat
from pathlib import Path
from typing import Any

from .protocol import HerdrError

MAX_TREE_ENTRIES = 400
MAX_PREVIEW_BYTES = 256 * 1024
MAX_RAW_IMAGE_BYTES = 12 * 1024 * 1024
MAX_GIT_FILES = 500
MAX_GIT_STDOUT_BYTES = 2 * 1024 * 1024

# 仅允许安全光栅图片进入 Blob 预览；主动文档型 SVG 按纯文本源码预览，禁止同源脚本风险
SAFE_RASTER_IMAGE_EXTS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".bmp",
    ".ico",
    ".avif",
}
MARKDOWN_EXTS = {".md", ".markdown", ".mdx"}

_STRIP_GIT_ENV_KEYS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_SUPER_PREFIX",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
)


def _clean_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_GIT_ENV_KEYS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["LC_ALL"] = "C"
    return env


def _sniff_raster_mime(ext: str, head: bytes) -> str | None:
    """校验安全光栅图片魔数，防止伪装 HTML/SVG 或非图片文件以图片 MIME 返回。"""
    if ext == ".png" and head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if ext in {".jpg", ".jpeg"} and head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if ext == ".gif" and (head.startswith(b"GIF87a") or head.startswith(b"GIF89a")):
        return "image/gif"
    if ext == ".webp" and len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if ext == ".bmp" and head.startswith(b"BM"):
        return "image/bmp"
    if ext == ".ico" and head.startswith((b"\x00\x00\x01\x00", b"\x00\x00\x02\x00")):
        return "image/x-icon"
    if ext == ".avif" and len(head) >= 12 and head[4:8] == b"ftyp":
        return "image/avif"
    return None


def _resolve_root(cwd: str) -> Path:
    raw = (cwd or "").strip()
    if not raw:
        raise HerdrError("bad_request", "缺少工作区路径 cwd")
    root = Path(raw).expanduser().resolve()
    if not root.is_dir():
        raise HerdrError("not_found", f"工作区目录不存在: {raw}")
    return root


def _validate_rel_parts(rel_path: str) -> list[str]:
    if "\x00" in rel_path:
        raise HerdrError("bad_request", "路径包含非法空字节")
    if rel_path.startswith("/"):
        raise HerdrError("forbidden", "拒绝访问项目目录之外的绝对路径")
    parts = [seg for seg in rel_path.split("/") if seg and seg != "."]
    if any(seg == ".." for seg in parts):
        raise HerdrError("forbidden", "拒绝访问项目目录之外的路径")
    return parts


def _resolve_under(root: Path, rel_path: str) -> Path:
    parts = _validate_rel_parts(rel_path)
    if not parts:
        return root
    candidate = root.joinpath(*parts)
    resolved = candidate.resolve()
    if resolved != root and root not in resolved.parents:
        raise HerdrError("forbidden", "拒绝访问项目目录之外的路径")
    return resolved


def _open_regular_under_root(root: Path, rel_path: str) -> tuple[int, os.stat_result, str]:
    """在单次打开链上按目录组件禁用符号链接穿越，返回 (fd, fstat, clean_rel)。"""
    parts = _validate_rel_parts(rel_path)
    if not parts:
        raise HerdrError("bad_request", "缺少文件路径")
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.open(str(root), dir_flags)
    try:
        for seg in parts[:-1]:
            try:
                nxt = os.open(seg, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                raise HerdrError("forbidden" if exc.errno == 40 else "not_found", f"无法打开目录组件: {seg}") from exc
            os.close(cur_fd)
            cur_fd = nxt
        try:
            fd = os.open(parts[-1], file_flags, dir_fd=cur_fd)
        except OSError as exc:
            if exc.errno == 40:  # ELOOP: 符号链接
                # 若符号链接目标仍在 root 内部且为普通文件，安全解析后再单次打开
                resolved = _resolve_under(root, "/".join(parts))
                if not resolved.is_file():
                    raise HerdrError("not_found", f"文件不存在: {rel_path}") from exc
                fd = os.open(str(resolved), os.O_RDONLY)
            else:
                raise HerdrError("not_found", f"文件不存在: {rel_path}") from exc
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise HerdrError("bad_request", f"目标不是普通文件: {rel_path}")
        return fd, st, "/".join(parts)
    finally:
        os.close(cur_fd)


def _browse_workspace_sync(cwd: str, rel_dir: str, show_hidden: bool) -> dict[str, Any]:
    root = _resolve_root(cwd)
    target = _resolve_under(root, rel_dir)
    if not target.is_dir():
        raise HerdrError("not_found", f"目录不存在: {rel_dir or '.'}")

    entries: list[dict[str, Any]] = []
    truncated = False
    try:
        with os.scandir(target) as it:
            scanned: list[tuple[bool, str, dict[str, Any]]] = []
            for de in it:
                name = de.name
                if name == ".git":
                    continue
                if not show_hidden and name.startswith("."):
                    continue
                try:
                    lst = de.stat(follow_symlinks=False)
                except OSError:
                    continue
                is_link = stat.S_ISLNK(lst.st_mode)
                if is_link:
                    # 符号链接必须校验目标位于 root 内，避免泄露外部元数据
                    try:
                        resolved = Path(de.path).resolve()
                    except OSError:
                        continue
                    if resolved != root and root not in resolved.parents:
                        continue
                    try:
                        st = resolved.stat()
                    except OSError:
                        continue
                else:
                    st = lst
                is_dir = stat.S_ISDIR(st.st_mode)
                if not is_dir and not stat.S_ISREG(st.st_mode):
                    continue
                rel = Path(de.path).relative_to(root).as_posix()
                scanned.append(
                    (
                        not is_dir,
                        name.lower(),
                        {
                            "name": name,
                            "path": rel,
                            "kind": "directory" if is_dir else "file",
                            "size": 0 if is_dir else int(st.st_size),
                            "mtime_ms": int(st.st_mtime * 1000),
                        },
                    )
                )
    except OSError as exc:
        raise HerdrError("io_error", f"读取目录失败: {exc}") from exc

    scanned.sort(key=lambda item: (item[0], item[1]))
    total_entries = len(scanned)
    if total_entries > MAX_TREE_ENTRIES:
        truncated = True
        scanned = scanned[:MAX_TREE_ENTRIES]
    entries = [item[2] for item in scanned]

    cur_rel = "" if target == root else target.relative_to(root).as_posix()
    parent_rel: str | None = None
    if cur_rel:
        parent_rel = "" if "/" not in cur_rel else cur_rel.rsplit("/", 1)[0]
    return {
        "root": str(root),
        "dir": cur_rel,
        "parent": parent_rel,
        "truncated": truncated,
        "total": total_entries,
        "entries": entries,
    }


async def browse_workspace_local(
    cwd: str,
    rel_dir: str = "",
    *,
    show_hidden: bool = False,
) -> dict[str, Any]:
    return await asyncio.to_thread(_browse_workspace_sync, cwd, rel_dir, show_hidden)


def _read_workspace_file_sync(cwd: str, rel_path: str, max_bytes: int) -> dict[str, Any]:
    root = _resolve_root(cwd)
    fd, st, clean_rel = _open_regular_under_root(root, rel_path)
    cap = max(4096, min(1024 * 1024, max_bytes))
    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(cap + 1)
    except OSError as exc:
        raise HerdrError("io_error", f"读取文件失败: {exc}") from exc

    name = Path(clean_rel).name
    ext = Path(clean_rel).suffix.lower()
    size = int(st.st_size)
    mtime_ms = int(st.st_mtime * 1000)
    mime = mimetypes.guess_type(name)[0] or "text/plain"

    if ext in SAFE_RASTER_IMAGE_EXTS:
        sniffed = _sniff_raster_mime(ext, raw[:32])
        if sniffed:
            return {
                "path": clean_rel,
                "name": name,
                "size": size,
                "mtime_ms": mtime_ms,
                "mime": sniffed,
                "is_binary": True,
                "is_image": True,
                "is_markdown": False,
                "truncated": False,
                "text": "",
            }

    truncated = len(raw) > cap
    if truncated:
        raw = raw[:cap]
    if b"\x00" in raw[:8192]:
        return {
            "path": clean_rel,
            "name": name,
            "size": size,
            "mtime_ms": mtime_ms,
            "mime": mime,
            "is_binary": True,
            "is_image": False,
            "is_markdown": False,
            "truncated": False,
            "text": "",
        }
    return {
        "path": clean_rel,
        "name": name,
        "size": size,
        "mtime_ms": mtime_ms,
        "mime": mime,
        "is_binary": False,
        "is_image": False,
        "is_markdown": ext in MARKDOWN_EXTS,
        "truncated": truncated,
        "text": raw.decode("utf-8", errors="replace"),
    }


async def read_workspace_file_local(
    cwd: str,
    rel_path: str,
    *,
    max_bytes: int = MAX_PREVIEW_BYTES,
    commit: str = "",
) -> dict[str, Any]:
    clean_commit = (commit or "").strip()
    if clean_commit:
        return await _read_workspace_file_at_commit(cwd, rel_path, clean_commit, max_bytes=max_bytes)
    return await asyncio.to_thread(_read_workspace_file_sync, cwd, rel_path, max_bytes)


def _read_workspace_binary_sync(cwd: str, rel_path: str) -> tuple[bytes, str]:
    root = _resolve_root(cwd)
    fd, st, clean_rel = _open_regular_under_root(root, rel_path)
    ext = Path(clean_rel).suffix.lower()
    if ext not in SAFE_RASTER_IMAGE_EXTS:
        os.close(fd)
        raise HerdrError("forbidden", "仅允许预览安全光栅图片文件（SVG 请以文本源码查看）")
    if st.st_size > MAX_RAW_IMAGE_BYTES:
        os.close(fd)
        raise HerdrError("too_large", "图片超过 12MB 预览上限")
    try:
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(MAX_RAW_IMAGE_BYTES + 1)
    except OSError as exc:
        raise HerdrError("io_error", f"读取图片失败: {exc}") from exc
    if len(data) > MAX_RAW_IMAGE_BYTES:
        raise HerdrError("too_large", "图片超过 12MB 预览上限")
    mime = _sniff_raster_mime(ext, data[:32])
    if not mime:
        raise HerdrError("bad_request", "图片文件头校验失败")
    return data, mime


async def read_workspace_binary_local(cwd: str, rel_path: str) -> tuple[bytes, str]:
    return await asyncio.to_thread(_read_workspace_binary_sync, cwd, rel_path)


async def _run_git_bytes(
    cwd: Path,
    args: list[str],
    *,
    timeout: float = 10.0,
    max_stdout: int = MAX_GIT_STDOUT_BYTES,
) -> tuple[int, bytes, bytes, bool]:
    """流式读取 Git 输出并硬性限制最大字节数，禁用可选索引锁、fsmonitor 与外部 diff 驱动。"""
    base_args = [
        "git",
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.quotePath=false",
        "-c",
        "diff.external=",
        "-c",
        "diff.mnemonicPrefix=false",
        *args,
    ]
    proc = await asyncio.create_subprocess_exec(
        *base_args,
        cwd=str(cwd),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_clean_git_env(),
    )
    assert proc.stdout is not None and proc.stderr is not None
    chunks: list[bytes] = []
    total = 0
    truncated = False

    async def _read_stdout() -> None:
        nonlocal total, truncated
        assert proc.stdout is not None
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            if total + len(chunk) > max_stdout:
                remain = max(0, max_stdout - total)
                if remain:
                    chunks.append(chunk[:remain])
                    total += remain
                truncated = True
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                break
            chunks.append(chunk)
            total += len(chunk)

    try:
        err_task = asyncio.create_task(proc.stderr.read(65536))
        await asyncio.wait_for(_read_stdout(), timeout=timeout)
        stderr_data = await asyncio.wait_for(err_task, timeout=2.0)
        rc = await asyncio.wait_for(proc.wait(), timeout=2.0)
    except (asyncio.TimeoutError, TimeoutError):
        try:
            proc.kill()
            await proc.wait()
        except OSError:
            pass
        return 124, b"".join(chunks), b"git timeout", True
    return rc, b"".join(chunks), stderr_data, truncated


async def _git_scope_info(root: Path) -> tuple[Path, str] | None:
    rc, out, _, _ = await _run_git_bytes(root, ["rev-parse", "--show-toplevel"], timeout=5.0, max_stdout=16384)
    if rc != 0 or not out.strip():
        return None
    toplevel = Path(out.decode("utf-8", errors="replace").strip()).resolve()
    try:
        rel_prefix = root.relative_to(toplevel).as_posix()
        if rel_prefix == ".":
            rel_prefix = ""
    except ValueError:
        return None
    return toplevel, rel_prefix


async def _read_workspace_file_at_commit(
    cwd: str, rel_path: str, commit: str, *, max_bytes: int = MAX_PREVIEW_BYTES
) -> dict[str, Any]:
    root = _resolve_root(cwd)
    if any(c not in "0123456789abcdefABCDEF" for c in commit):
        raise HerdrError("bad_request", "无效的提交哈希")
    parts = _validate_rel_parts(rel_path)
    if not parts:
        raise HerdrError("bad_request", "缺少文件路径")
    clean_rel = "/".join(parts)
    scope_info = await _git_scope_info(root)
    if not scope_info:
        raise HerdrError("not_found", "当前目录不是 Git 仓库")
    toplevel, rel_prefix = scope_info
    repo_rel = f"{rel_prefix}/{clean_rel}" if rel_prefix else clean_rel
    cap = max(4096, min(1024 * 1024, max_bytes))
    rc, raw, _, trunc = await _run_git_bytes(
        toplevel, ["show", f"{commit}:{repo_rel}"], timeout=10.0, max_stdout=cap + 1
    )
    if rc != 0 and not trunc:
        raise HerdrError("not_found", f"提交 {commit[:8]} 中不存在文件 {clean_rel}")
    if len(raw) > cap:
        raw = raw[:cap]
        trunc = True
    name = Path(clean_rel).name
    ext = Path(clean_rel).suffix.lower()
    mime = mimetypes.guess_type(name)[0] or "text/plain"
    is_bin = b"\x00" in raw[:8192]
    return {
        "path": clean_rel,
        "name": name,
        "size": len(raw),
        "mtime_ms": 0,
        "mime": mime,
        "is_binary": is_bin,
        "is_image": False,
        "is_markdown": (not is_bin) and (ext in MARKDOWN_EXTS),
        "truncated": trunc,
        "text": "" if is_bin else raw.decode("utf-8", errors="replace"),
    }


def _count_untracked_lines_sync(root: Path, rel_path: str) -> tuple[int | None, int | None]:
    try:
        fd, st, _ = _open_regular_under_root(root, rel_path)
    except HerdrError:
        return None, None
    try:
        if st.st_size > 2 * 1024 * 1024:
            os.close(fd)
            return None, None
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(2 * 1024 * 1024 + 1)
    except OSError:
        return None, None
    if len(data) > 2 * 1024 * 1024 or b"\x00" in data[:8192]:
        return None, None
    return data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0), 0


def _strip_prefix(repo_path: str, rel_prefix: str) -> str | None:
    if not rel_prefix:
        return repo_path
    pfx = rel_prefix + "/"
    if repo_path.startswith(pfx):
        return repo_path[len(pfx) :]
    return None


def _parse_numstat_z(raw: bytes, rel_prefix: str) -> dict[str, tuple[int | None, int | None]]:
    """解析 `git diff/show --numstat -z` 输出，完整保留含空格、非 ASCII、引号与重命名的路径。"""
    out: dict[str, tuple[int | None, int | None]] = {}
    tokens = raw.split(b"\x00")
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        text = tok.decode("utf-8", errors="replace")
        parts = text.split("\t", 2)
        if len(parts) < 3:
            continue
        add_s, del_s, path_field = parts
        add_v = None if add_s == "-" else (int(add_s) if add_s.isdigit() else None)
        del_v = None if del_s == "-" else (int(del_s) if del_s.isdigit() else None)
        if path_field == "":
            # 重命名条目格式：<add>\t<del>\t\0<old_path>\0<new_path>\0
            if i + 1 < n:
                _old_p = tokens[i].decode("utf-8", errors="replace")
                new_p = tokens[i + 1].decode("utf-8", errors="replace")
                i += 2
                mapped = _strip_prefix(new_p, rel_prefix)
                if mapped is not None:
                    out[mapped] = (add_v, del_v)
        else:
            mapped = _strip_prefix(path_field, rel_prefix)
            if mapped is not None:
                out[mapped] = (add_v, del_v)
    return out


def _parse_porcelain_z(raw: bytes, rel_prefix: str) -> list[dict[str, Any]]:
    """解析 `git status --porcelain=v1 -z -uall`，零字符失真。"""
    tokens = raw.split(b"\x00")
    out: list[dict[str, Any]] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        i += 1
        if len(tok) < 4:
            continue
        xy = tok[:2].decode("ascii", errors="replace")
        path = tok[3:].decode("utf-8", errors="replace")
        old_path = ""
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if i < n:
                old_path = tokens[i].decode("utf-8", errors="replace")
                i += 1
        mapped = _strip_prefix(path, rel_prefix)
        if mapped is None:
            continue
        if xy == "??":
            status = "A"
            untracked = True
        elif "U" in xy or xy in {"AA", "DD"}:
            status = "U"
            untracked = False
        elif xy[0] == "D" or xy[1] == "D":
            status = "D"
            untracked = False
        elif xy[0] == "A" or xy[1] == "A":
            status = "A"
            untracked = False
        elif xy[0] == "R" or xy[1] == "R":
            status = "R"
            untracked = False
        else:
            status = "M"
            untracked = False
        out.append({"path": mapped, "old_path": old_path, "status": status, "untracked": untracked, "xy": xy})
    return out


async def git_status_local(cwd: str, scope: str = "wt") -> dict[str, Any]:
    """查询本机 Git 分支、最近提交，以及严格限定在工作区目录内的未提交改动或指定提交的文件清单。"""
    root = _resolve_root(cwd)
    scope_info = await _git_scope_info(root)
    if not scope_info:
        return {
            "is_git_repo": False,
            "toplevel": "",
            "branch": "",
            "scope": scope or "wt",
            "files": [],
            "commits": [],
            "total_added": 0,
            "total_removed": 0,
            "total_files": 0,
            "truncated": False,
        }
    toplevel, rel_prefix = scope_info
    scope_path_args = ["--", f":(literal){rel_prefix}"] if rel_prefix else []

    rc_b, br_out, _, _ = await _run_git_bytes(toplevel, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=5.0, max_stdout=4096)
    branch = br_out.decode("utf-8", errors="replace").strip() if rc_b == 0 else ""

    rc_log, log_out, _, _ = await _run_git_bytes(
        toplevel,
        ["log", "-n", "20", "--format=%H%x1f%h%x1f%s%x1f%cr%x1f%an", *scope_path_args],
        timeout=6.0,
        max_stdout=65536,
    )
    commits: list[dict[str, Any]] = []
    if rc_log == 0:
        for line in log_out.decode("utf-8", errors="replace").splitlines():
            parts = line.split("\x1f")
            if len(parts) >= 5:
                commits.append(
                    {
                        "sha": parts[0],
                        "short": parts[1],
                        "subject": parts[2],
                        "time": parts[3],
                        "author": parts[4],
                    }
                )

    clean_scope = (scope or "wt").strip()
    files: list[dict[str, Any]] = []
    total_files = 0
    truncated = False

    if clean_scope.startswith("commit:"):
        sha = clean_scope.split(":", 1)[1].strip()
        if not sha or any(c not in "0123456789abcdefABCDEF" for c in sha):
            raise HerdrError("bad_request", f"无效的提交哈希: {sha}")
        rc_s, ns_out, _, _ = await _run_git_bytes(
            toplevel, ["show", "--numstat", "-z", "--no-textconv", "--format=", sha, *scope_path_args]
        )
        rc_ns, st_out, _, _ = await _run_git_bytes(
            toplevel, ["show", "--name-status", "-z", "--no-textconv", "--format=", sha, *scope_path_args]
        )
        stats = _parse_numstat_z(ns_out, rel_prefix) if rc_s == 0 else {}
        if rc_ns == 0:
            tokens = st_out.split(b"\x00")
            idx = 0
            while idx < len(tokens):
                code_b = tokens[idx]
                idx += 1
                if not code_b:
                    continue
                code = code_b.decode("ascii", errors="replace").strip()
                if not code:
                    continue
                if code[0] in ("R", "C") and idx + 1 < len(tokens):
                    _old_p = tokens[idx].decode("utf-8", errors="replace")
                    path = tokens[idx + 1].decode("utf-8", errors="replace")
                    idx += 2
                elif idx < len(tokens):
                    path = tokens[idx].decode("utf-8", errors="replace")
                    idx += 1
                else:
                    break
                mapped = _strip_prefix(path, rel_prefix)
                if mapped is None:
                    continue
                add_v, del_v = stats.get(mapped, (None, None))
                files.append(
                    {
                        "path": mapped,
                        "status": code[:1] if code[:1] in {"A", "D", "R", "C", "M", "T"} else "M",
                        "untracked": False,
                        "added": add_v,
                        "removed": del_v,
                    }
                )
        total_files = len(files)
        if total_files > MAX_GIT_FILES:
            truncated = True
            files = files[:MAX_GIT_FILES]
    else:
        rc_st, st_out, _, st_trunc = await _run_git_bytes(
            toplevel, ["status", "--porcelain=v1", "-z", "-uall", *scope_path_args]
        )
        rc_head, _, _, _ = await _run_git_bytes(toplevel, ["rev-parse", "--verify", "HEAD"], timeout=4.0, max_stdout=256)
        has_head = rc_head == 0
        if has_head:
            rc_num, num_out, _, _ = await _run_git_bytes(
                toplevel, ["diff", "--numstat", "-z", "--no-textconv", "HEAD", *scope_path_args]
            )
            stats = _parse_numstat_z(num_out, rel_prefix) if rc_num == 0 else {}
        else:
            rc_num, num_out, _, _ = await _run_git_bytes(
                toplevel, ["diff", "--cached", "--numstat", "-z", "--no-textconv", *scope_path_args]
            )
            stats = _parse_numstat_z(num_out, rel_prefix) if rc_num == 0 else {}

        parsed = _parse_porcelain_z(st_out, rel_prefix) if (rc_st == 0 or st_trunc) else []
        total_files = len(parsed)
        if total_files > MAX_GIT_FILES or st_trunc:
            truncated = True
            parsed = parsed[:MAX_GIT_FILES]

        for row in parsed:
            p = row["path"]
            status = row["status"]
            untracked = bool(row.get("untracked"))
            add_v, del_v = stats.get(p, (None, None))
            if untracked and add_v is None:
                add_v, del_v = await asyncio.to_thread(_count_untracked_lines_sync, root, p)
            files.append(
                {
                    "path": p,
                    "status": status,
                    "untracked": untracked,
                    "added": add_v,
                    "removed": del_v,
                }
            )

    total_added = sum(int(f["added"]) for f in files if isinstance(f.get("added"), int))
    total_removed = sum(int(f["removed"]) for f in files if isinstance(f.get("removed"), int))
    return {
        "is_git_repo": True,
        "toplevel": str(toplevel),
        "branch": branch,
        "scope": clean_scope,
        "files": files,
        "commits": commits,
        "total_added": total_added,
        "total_removed": total_removed,
        "total_files": total_files,
        "truncated": truncated,
    }


def _build_untracked_diff_sync(root: Path, rel_path: str, cap: int) -> tuple[str, bool, bool]:
    fd, st, clean_rel = _open_regular_under_root(root, rel_path)
    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(cap + 1)
    except OSError as exc:
        raise HerdrError("io_error", f"读取未跟踪文件失败: {exc}") from exc
    if b"\x00" in raw[:8192]:
        return "", True, False
    truncated = len(raw) > cap
    if truncated:
        raw = raw[:cap]
    lines = raw.decode("utf-8", errors="replace").splitlines()
    header = [
        f"diff --git a/{clean_rel} b/{clean_rel}",
        "new file mode 100644",
        "--- /dev/null",
        f"+++ b/{clean_rel}",
        f"@@ -0,0 +1,{len(lines)} @@",
    ]
    patch = "\n".join(header + [f"+{ln}" for ln in lines])
    return patch, False, truncated


async def git_diff_local(
    cwd: str,
    path: str = "",
    commit: str = "",
    *,
    max_bytes: int = MAX_PREVIEW_BYTES,
) -> dict[str, Any]:
    """读取限定在工作区目录内的单文件或指定提交 Unified Diff；仅对真实未跟踪文件构造新增补丁。"""
    root = _resolve_root(cwd)
    scope_info = await _git_scope_info(root)
    if not scope_info:
        raise HerdrError("not_found", "当前目录不是 Git 仓库")
    toplevel, rel_prefix = scope_info
    clean_path = "/".join(_validate_rel_parts(path)) if path.strip() else ""
    repo_target = f"{rel_prefix}/{clean_path}" if (rel_prefix and clean_path) else (clean_path or rel_prefix)
    path_args = ["--", f":(literal){repo_target}"] if repo_target else []
    clean_commit = (commit or "").strip()
    cap = max(8192, min(1024 * 1024, max_bytes))

    if clean_commit:
        if any(c not in "0123456789abcdefABCDEF" for c in clean_commit):
            raise HerdrError("bad_request", "无效的提交哈希")
        cmd = ["show", "--no-ext-diff", "--no-textconv", "--format=", clean_commit, *path_args]
        rc_d, raw_patch, _, trunc = await _run_git_bytes(toplevel, cmd, timeout=12.0, max_stdout=cap + 1)
        if rc_d != 0 and not trunc:
            raise HerdrError("not_found", f"无法读取提交 Diff: {clean_commit}")
        patch = raw_patch[:cap].decode("utf-8", errors="replace")
        is_binary = "Binary files " in patch or "GIT binary patch" in patch
        return {"path": clean_path, "commit": clean_commit, "patch": patch, "is_binary": is_binary, "truncated": trunc or len(raw_patch) > cap}

    rc_head, _, _, _ = await _run_git_bytes(toplevel, ["rev-parse", "--verify", "HEAD"], timeout=4.0, max_stdout=256)
    has_head = rc_head == 0
    if has_head:
        cmd = ["diff", "--no-ext-diff", "--no-textconv", "HEAD", *path_args]
    else:
        cmd = ["diff", "--cached", "--no-ext-diff", "--no-textconv", *path_args]
    rc_d, raw_patch, _, trunc = await _run_git_bytes(toplevel, cmd, timeout=12.0, max_stdout=cap + 1)
    if rc_d != 0 and not trunc:
        raise HerdrError("io_error", "读取工作区 Git Diff 失败")
    patch = raw_patch[:cap].decode("utf-8", errors="replace")
    is_trunc = trunc or len(raw_patch) > cap

    if not patch.strip() and clean_path:
        # 仅当 git status 明确标记该文件为未跟踪 (??) 时才构造新增 Diff，绝不对未修改文件伪造新增补丁
        rc_st, st_out, _, _ = await _run_git_bytes(
            toplevel, ["status", "--porcelain=v1", "-z", "-uall", "--", f":(literal){repo_target}"], timeout=6.0, max_stdout=16384
        )
        entries = _parse_porcelain_z(st_out, rel_prefix) if rc_st == 0 else []
        if any(e["path"] == clean_path and e.get("untracked") for e in entries):
            u_patch, u_bin, u_trunc = await asyncio.to_thread(_build_untracked_diff_sync, root, clean_path, cap)
            return {
                "path": clean_path,
                "commit": "",
                "patch": u_patch,
                "is_binary": u_bin,
                "truncated": u_trunc,
            }

    is_binary = "Binary files " in patch or "GIT binary patch" in patch
    return {"path": clean_path, "commit": "", "patch": patch, "is_binary": is_binary, "truncated": is_trunc}

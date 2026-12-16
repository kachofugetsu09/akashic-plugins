"""跨源行为研究执行器与可演化行为规律本（watch/patterns.md）。"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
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

MAX_ACTIVE_PATTERNS = 12
MAX_PATTERN_CHARS = 900
MAX_PATTERNS_DOC_CHARS = 10_000
MAX_EVIDENCE_BYTES = 32_768
EVIDENCE_KEEP_DAYS = 90

VALID_STATUSES = ("候选", "初步支持", "多次复现", "受质疑")
_STATUS_SET = frozenset(VALID_STATUSES)
_PATTERN_HEAD_RE = re.compile(r"^##\s+(P\d{3,})\s+(.+?)\s*$")
_FIELD_RE = re.compile(r"^(状态|类型|更新|复验|适用|证据|限制|反例|竞争解释|可改变的判断|下次验证|证据索引)[：:]\s*(.*)$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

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
)

_FORBIDDEN_CODE_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\bsubprocess\b", "subprocess"),
    (r"\bos\.(?:system|popen|spawn\w*|exec\w*|remove|unlink|rmdir|rename|replace|chmod|chown|symlink|link)\b", "os mutating/exec"),
    (r"\bshutil\.(?:rmtree|move|copy|copy2|copytree)\b", "shutil write"),
    (r"\.(?:unlink|rmdir|rename|replace|write_text|write_bytes|touch)\s*\(", "pathlib write"),
    (r"\bopen\s*\([^)]*,\s*(?:mode\s*=\s*)?['\"][^'\"]*[wax+]", "open write mode"),
    (r"\b(?:urllib|http\.client|socket|requests|httpx|aiohttp|ftplib|smtplib)\b", "network module"),
    (r"\b(?:DROP\s+TABLE|DELETE\s+FROM|UPDATE\s+\w+\s+SET|INSERT\s+INTO|ALTER\s+TABLE|CREATE\s+TABLE|ATTACH\s+DATABASE)\b", "sql write"),
    (r"feishu|model-registry|gcp-saved-tokens|read-token|api_key", "sensitive path"),
)

# 在子进程执行用户代码前装入运行时只读与禁网守卫，作为静态检查之外的第二道防线。
_SANDBOX_BOOTSTRAP = r'''
import builtins as _b
import io as _io
import os as _os
import pathlib as _pl
import socket as _sock
import sqlite3 as _sq
import sys as _sys

_WS = _pl.Path(_os.environ["STUDY_WORKSPACE"]).resolve()
_FORBIDDEN = ("model-registry", ".env", "read-token", "gcp-saved-tokens", ".pem",
              "config.input.json", "config.local.toml", "feishu", "api_key")

def _check_path(raw):
    text = _os.fspath(raw)
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    low = text.lower()
    for tok in _FORBIDDEN:
        if tok in low:
            raise PermissionError(f"forbidden path: {tok}")
    # Strip file: URI wrapper if present
    clean = text
    if clean.startswith("file:"):
        clean = clean[5:].split("?", 1)[0]
    p = _pl.Path(clean)
    if p.is_absolute():
        resolved = p.resolve()
        if not (str(resolved) == str(_WS) or str(resolved).startswith(str(_WS) + _os.sep)):
            # Allow standard Python stdlib / tmp reads only inside system dirs
            if not any(str(resolved).startswith(pref) for pref in ("/usr/", "/lib", _sys.prefix, _sys.base_prefix)):
                raise PermissionError(f"path outside workspace: {resolved}")
    return text

_orig_open = _b.open
_orig_io_open = _io.open
def _ro_open(file, mode="r", *args, **kwargs):
    if any(ch in str(mode) for ch in ("w", "a", "x", "+")):
        raise PermissionError("write mode disabled in study sandbox")
    if isinstance(file, (str, bytes, _os.PathLike)):
        _check_path(file)
    return _orig_open(file, mode, *args, **kwargs)
_b.open = _ro_open
_io.open = _ro_open

_orig_connect = _sq.connect
def _ro_connect(database, *args, **kwargs):
    if isinstance(database, (str, bytes, _os.PathLike)):
        text = _check_path(database)
        if text != ":memory:":
            if not text.startswith("file:"):
                text = f"file:{_pl.Path(text).resolve()}?mode=ro"
                kwargs["uri"] = True
            elif "mode=ro" not in text:
                sep = "&" if "?" in text else "?"
                text = f"{text}{sep}mode=ro"
                kwargs["uri"] = True
            database = text
    return _orig_connect(database, *args, **kwargs)
_sq.connect = _ro_connect

def _deny(*args, **kwargs):
    raise PermissionError("operation disabled in study sandbox")

for _fn in ("remove", "unlink", "rmdir", "rename", "replace", "mkdir", "makedirs", "system", "popen"):
    if hasattr(_os, _fn):
        setattr(_os, _fn, _deny)
_sock.socket = _deny
_sock.create_connection = _deny

_code = _orig_open(_sys.argv[1], "r", encoding="utf-8").read()
_ns = {"__name__": "__main__", "WORKSPACE": str(_WS)}
exec(compile(_code, "<study_python>", "exec"), _ns)
'''


@dataclass(frozen=True, slots=True)
class StudyBudget:
    max_model_calls: int = 14
    max_query_calls: int = 10
    max_tool_output_chars: int = 2400
    max_total_tool_chars: int = 18_000
    max_input_tokens: int = 280_000
    max_output_tokens_per_call: int = 4096
    max_wall_seconds: float = 300.0
    python_timeout_seconds: float = 20.0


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


def parse_patterns(content: str) -> list[PatternEntry]:
    """解析 watch/patterns.md 为结构化条目列表，容忍轻度多行续写。"""
    entries: list[PatternEntry] = []
    cur_id = ""
    cur_title = ""
    fields: dict[str, list[str]] = {}
    cur_field = ""

    def flush() -> None:
        if not cur_id:
            return
        get = lambda k: " ".join(fields.get(k, ())).strip()
        entries.append(
            PatternEntry(
                id=cur_id,
                title=cur_title,
                status=get("状态") or "候选",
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

    for raw in content.splitlines():
        line = raw.strip()
        if m_head := _PATTERN_HEAD_RE.match(line):
            flush()
            cur_id = m_head.group(1).strip()
            cur_title = m_head.group(2).strip()
            fields = {}
            cur_field = ""
            continue
        if not cur_id or not line or line == "---":
            continue
        if m_field := _FIELD_RE.match(line):
            cur_field = m_field.group(1)
            val = m_field.group(2).strip()
            fields[cur_field] = [val] if val else []
        elif cur_field:
            fields.setdefault(cur_field, []).append(line)
    flush()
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


def render_patterns_doc(entries: Sequence[PatternEntry]) -> str:
    header = (
        "# 行为规律研究记录\n\n"
        "> 由 `study` Loop 维护的可演化实证记录（活跃上限 12 条，总长上限 10,000 字）。"
        "候选与初步支持不直接等同于长期定论；涉及开口时机或判断口径的改动由 `meta` 经 `WATCH.md` + `[改]` 契约灰度回验。\n"
    )
    if not entries:
        return header
    body = "\n\n---\n\n".join(entry.render() for entry in entries)
    return f"{header}\n{body}\n"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _next_pattern_id(active: Sequence[PatternEntry], archive_dir: Path) -> str:
    max_num = 0
    for entry in active:
        if entry.id.startswith("P") and entry.id[1:].isdigit():
            max_num = max(max_num, int(entry.id[1:]))
    if archive_dir.is_dir():
        for arch in archive_dir.glob("archive-*.md"):
            try:
                text = arch.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for m in re.finditer(r"^##\s+P(\d{3,})\b", text, re.MULTILINE):
                max_num = max(max_num, int(m.group(1)))
    return f"P{max_num + 1:03d}"


def _append_archive(watch_root: Path, entry: PatternEntry, today: date, reason: str) -> str:
    arch_dir = watch_root / PATTERNS_DIR
    arch_dir.mkdir(parents=True, exist_ok=True)
    rel = f"watch/{PATTERNS_DIR}/archive-{today:%Y-%m}.md"
    path = arch_dir / f"archive-{today:%Y-%m}.md"
    existing = path.read_text(encoding="utf-8") if path.is_file() else f"# 行为规律归档（{today:%Y-%m}）\n"
    stamp = f"\n\n<!-- archived {today.isoformat()} reason={reason} -->\n"
    _atomic_write(path, existing.rstrip() + stamp + entry.render() + "\n")
    return rel


def prune_old_evidence(watch_root: Path, today: date, keep_days: int = EVIDENCE_KEEP_DAYS) -> int:
    ev_dir = watch_root / PATTERNS_DIR / EVIDENCE_DIR
    if not ev_dir.is_dir():
        return 0
    cutoff = today - timedelta(days=keep_days)
    removed = 0
    for path in ev_dir.glob("*.json"):
        m = re.search(r"(\d{4})(\d{2})(\d{2})\.json$", path.name)
        if not m:
            continue
        try:
            file_day = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            continue
        if file_day < cutoff:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def commit_pattern(
    watch_root: Path,
    today: date,
    payload: Mapping[str, object],
) -> tuple[bool, str, list[str], str]:
    """校验并原子提交单条行为规律（新增或修订），返回 (ok, message, changed_rels, pattern_id)。"""
    patterns_path = watch_root / PATTERNS_FILE
    existing_text = patterns_path.read_text(encoding="utf-8") if patterns_path.is_file() else ""
    active = parse_patterns(existing_text)
    arch_dir = watch_root / PATTERNS_DIR

    raw_id = str(payload.get("pattern_id") or "").strip().upper()
    if raw_id and not re.fullmatch(r"P\d{3,}", raw_id):
        return False, f"pattern_id 格式无效（应如 P001）：{raw_id}", [], ""
    target_id = raw_id or _next_pattern_id(active, arch_dir)

    title = _clean_field(payload.get("title"), 60)
    status = _clean_field(payload.get("status"), 16)
    kind = _clean_field(payload.get("kind") or "行为关联", 20)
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
    missing = [
        name for name, val in (
            ("title", title),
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

    # 校验并准备可选精简统计底表
    changed: list[str] = []
    evidence_ref = ""
    raw_ev = payload.get("evidence_summary")
    ev_bytes: bytes | None = None
    ev_path: Path | None = None
    if raw_ev is not None:
        if not isinstance(raw_ev, Mapping):
            return False, "evidence_summary 必须是 JSON 对象（仅放汇总统计口径，不放聊天或定位原文）", [], ""
        ev_text = json.dumps(raw_ev, ensure_ascii=False, indent=2)
        ev_bytes = ev_text.encode("utf-8")
        if len(ev_bytes) > MAX_EVIDENCE_BYTES:
            return False, f"evidence_summary 超出 32KB 上限（当前 {len(ev_bytes)} 字节），请只保留汇总统计", [], ""
        ev_name = f"{target_id}-{today:%Y%m%d}.json"
        ev_path = watch_root / PATTERNS_DIR / EVIDENCE_DIR / ev_name
        evidence_ref = f"{PATTERNS_DIR}/{EVIDENCE_DIR}/{ev_name}"
    else:
        # 修订已有条目且未传新底表时，沿用原有证据索引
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

    retire_id = str(payload.get("retire_id") or "").strip().upper()
    retire_reason = _clean_field(payload.get("retire_reason") or "retired", 60)
    retired_entry: PatternEntry | None = None
    new_active: list[PatternEntry] = []
    replaced = False
    for old in active:
        if retire_id and old.id == retire_id and old.id != target_id:
            retired_entry = old
            continue
        if old.id == target_id:
            new_active.append(entry)
            replaced = True
        else:
            new_active.append(old)
    if not replaced:
        new_active.append(entry)

    # 容量检查：满额时仅允许自动清理已超 30 天无增量的候选条目，绝不静默删有效旧规律
    auto_retired: list[PatternEntry] = []
    if len(new_active) > MAX_ACTIVE_PATTERNS:
        stale_cutoff = (today - timedelta(days=30)).isoformat()
        kept: list[PatternEntry] = []
        for item in new_active:
            if (
                len(kept) + (len(new_active) - len(kept) - len(auto_retired)) > MAX_ACTIVE_PATTERNS
                and item.id != target_id
                and item.status == "候选"
                and item.updated
                and item.updated < stale_cutoff
            ):
                auto_retired.append(item)
            else:
                kept.append(item)
        new_active = kept

    if len(new_active) > MAX_ACTIVE_PATTERNS:
        return (
            False,
            f"活跃规律已达上限（{MAX_ACTIVE_PATTERNS} 条）且无过期候选可自动归档；"
            "请修订已有条、传 retire_id 归档失效旧条，或调用 finish_study(no_change)",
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

    # 所有校验通过后再落盘，保证错误时原文件一字不动
    if ev_path is not None and ev_bytes is not None:
        _atomic_write(ev_path, ev_bytes.decode("utf-8"))
        changed.append(f"watch/{PATTERNS_DIR}/{EVIDENCE_DIR}/{ev_path.name}")
    if retired_entry is not None:
        changed.append(_append_archive(watch_root, retired_entry, today, retire_reason))
    for stale in auto_retired:
        changed.append(_append_archive(watch_root, stale, today, "stale_candidate_30d"))

    _atomic_write(patterns_path, doc)
    changed.append(f"watch/{PATTERNS_FILE}")
    prune_old_evidence(watch_root, today)
    return True, f"已提交 {target_id}（{title}，状态：{status}），当前活跃 {len(new_active)} 条。", sorted(set(changed)), target_id


def _is_forbidden_path(text: str) -> bool:
    low = text.lower()
    return any(tok in low for tok in _FORBIDDEN_PATH_TOKENS)


def _study_read(workspace_root: Path, raw_path: object, offset: object = 0, limit: object = 100, max_chars: int = 2400) -> str:
    text_path = str(raw_path or "").strip()
    if not text_path:
        return "ERROR: path 不能为空"
    if _is_forbidden_path(text_path):
        return "ERROR: 路径命中敏感/红线黑名单，禁止读取"
    ws = workspace_root.resolve()
    cand = Path(text_path)
    resolved = cand.resolve() if cand.is_absolute() else (ws / cand).resolve()
    allowed_roots = (ws / "watch", ws / "memory")
    if not any(resolved == root or str(resolved).startswith(str(root) + os.sep) for root in allowed_roots):
        return f"ERROR: 仅允许读取工作区 watch/ 与 memory/ 下的文件：{text_path}"
    if _is_forbidden_path(str(resolved)):
        return "ERROR: 路径命中敏感/红线黑名单，禁止读取"
    if not resolved.is_file():
        return f"ERROR: 文件不存在：{text_path}"
    try:
        raw_bytes = resolved.read_bytes()
    except OSError as error:
        return f"ERROR: 读取失败：{error}"
    if b"\0" in raw_bytes[:1024]:
        return "ERROR: 二进制文件请用 study_python 只读查询"
    lines = raw_bytes.decode("utf-8", "replace").splitlines()
    try:
        off = max(0, int(cast(int | str, offset or 0)))
    except (TypeError, ValueError):
        off = 0
    try:
        lim = min(200, max(1, int(cast(int | str, limit or 100))))
    except (TypeError, ValueError):
        lim = 100
    chunk = "\n".join(f"{off + i + 1}→{line}" for i, line in enumerate(lines[off : off + lim]))
    if len(chunk) > max_chars:
        chunk = chunk[:max_chars] + "\n…[truncated]"
    rel = resolved.relative_to(ws)
    return f"[{rel} lines {off + 1}-{min(len(lines), off + lim)} / {len(lines)}]\n{chunk}"


def _study_python(workspace_root: Path, code: object, *, timeout_s: float = 20.0, max_chars: int = 2400) -> str:
    src = str(code or "").strip()
    if not src:
        return "ERROR: code 不能为空"
    for pattern, label in _FORBIDDEN_CODE_PATTERNS:
        if re.search(pattern, src, re.IGNORECASE):
            return f"ERROR: 代码命中只读/安全限制（{label}），仅允许只读统计与聚合计算。"

    ws = workspace_root.resolve()
    with tempfile.TemporaryDirectory(prefix="watch-study-py-") as tmpdir:
        tmp = Path(tmpdir)
        boot_path = tmp / "_boot.py"
        user_path = tmp / "_query.py"
        boot_path.write_text(_SANDBOX_BOOTSTRAP, encoding="utf-8")
        user_path.write_text(src, encoding="utf-8")
        clean_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": tmpdir,
            "TMPDIR": tmpdir,
            "STUDY_WORKSPACE": str(ws),
            "PYTHONUTF8": "1",
        }
        try:
            proc = subprocess.run(
                [sys.executable, "-I", str(boot_path), str(user_path)],
                cwd=tmpdir,
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired:
            return f"ERROR: 脚本超时（>{int(timeout_s)}s），请缩小扫描范围或加 SQL LIMIT/索引。"
        except OSError as error:
            return f"ERROR: 无法启动只读分析子进程：{error}"

    if proc.returncode != 0:
        err_lines = [line.strip() for line in proc.stderr.splitlines() if line.strip()]
        brief = " | ".join(err_lines[-3:]) if err_lines else f"exit_code={proc.returncode}"
        return f"ERROR ({proc.returncode}): {brief[:400]}"

    out = proc.stdout.strip()
    if not out:
        return "OK (no stdout)"
    if len(out) > max_chars:
        out = out[:max_chars] + "\n…[truncated: 请只打印精炼聚合表格与统计值，不要打印原始明细行]"
    return out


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


STUDY_TOOLS: tuple[Mapping[str, object], ...] = (
    _tool_def(
        "study_read",
        "只读分页读取工作区 watch/ 或 memory/ 下的文本文件。",
        {
            "path": {"type": "string", "description": "相对工作区或绝对路径（限 watch/ 与 memory/）"},
            "offset": {"type": "integer", "description": "起始行号（0-based），默认 0"},
            "limit": {"type": "integer", "description": "读取行数，最多 200，默认 100"},
        },
        ("path",),
    ),
    _tool_def(
        "study_python",
        "在无网只读沙箱中执行 Python 3 统计脚本（读取工作区 timeline/journal/events 与 plugin-data 只读 SQLite，计算对照组、分位数与反例）。请仅打印精炼统计表，输出上限 2400 字。",
        {
            "code": {"type": "string", "description": "只读 Python 3 脚本（内置变量 WORKSPACE 指向工作区根目录，SQLite 自动以只读模式打开）"},
        },
        ("code",),
    ),
    _tool_def(
        "submit_pattern",
        "校验并原子提交 1 条新增或修订的行为规律到 watch/patterns.md（每轮最多 1 条）。",
        {
            "pattern_id": {"type": "string", "description": "修订已有规律时填如 P001；新增留空由系统分配"},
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
            "retire_id": {"type": "string", "description": "可选：若需归档某条失效/被替代旧规律，填其 ID 如 P002"},
            "retire_reason": {"type": "string", "description": "归档理由"},
        },
        ("title", "status", "recheck", "scope", "evidence", "limits", "counterexample", "alternatives", "impact", "next_check"),
    ),
    _tool_def(
        "finish_study",
        "以无变化（no_change）或证据不足（inconclusive）合法结束本轮研究，不改 patterns.md。",
        {
            "outcome": {"type": "string", "enum": ["no_change", "inconclusive"]},
            "summary": {"type": "string", "description": "简明说明核查了什么、为何无增量或证据不足"},
        },
        ("outcome", "summary"),
    ),
)

FINALIZE_TOOLS: tuple[Mapping[str, object], ...] = STUDY_TOOLS[2:]


def build_data_inventory(workspace_root: Path) -> str:
    """扫描当前工作区可用的只读历史数据源，避免硬编码特定用户的私人应用或路径。"""
    lines: list[str] = [f"工作区根目录（只读，Python 中可用 `WORKSPACE` 变量）：`{workspace_root}`"]
    watch_dir = workspace_root / "watch"
    for label, rel, glob_pat in (
        ("月度时间线", "watch/timeline", "*.md"),
        ("每日见闻日志", "watch/journal", "*.md"),
        ("原始事件流", "watch/events", "*.jsonl"),
    ):
        d = workspace_root / rel
        if d.is_dir():
            files = sorted(d.glob(glob_pat))
            if files:
                span = f"{files[0].name} .. {files[-1].name}" if len(files) > 1 else files[0].name
                lines.append(f"- `{rel}/`（{label}）：{len(files)} 个文件（{span}）")
    if (watch_dir / "archive.md").is_file():
        lines.append("- `watch/archive.md`：历史已结账押注与提醒记录")
    if (workspace_root / "memory" / "topics").is_dir():
        topics = sorted(p.name for p in (workspace_root / "memory" / "topics").glob("*.md") if not _is_forbidden_path(p.name))
        if topics:
            lines.append(f"- `memory/topics/`：{len(topics)} 份专题（{', '.join(topics[:12])}{'…' if len(topics) > 12 else ''}）")
    pd_dir = workspace_root / "plugin-data"
    if pd_dir.is_dir():
        dbs: list[str] = []
        for db in sorted(pd_dir.glob("*/*.sqlite3")):
            rel = str(db.relative_to(workspace_root))
            if _is_forbidden_path(rel):
                continue
            dbs.append(f"`{rel}`")
        if dbs:
            lines.append(f"- `plugin-data/` 只读 SQLite 库：{', '.join(dbs[:10])}{'…' if len(dbs) > 10 else ''}")
    return "\n".join(lines)


def _encode_args(arguments: Mapping[str, object] | str) -> str:
    return arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)


def _estimate_messages_tokens(messages: Sequence[Mapping[str, object]]) -> int:
    chars = sum(len(json.dumps(msg, ensure_ascii=False)) for msg in messages)
    return max(1, chars // 3)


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
) -> StudyResult:
    """在硬预算、无网只读隔离边界内跑完一轮跨源行为研究并提交结构化成果。"""
    workspace_root = watch_root.parent
    messages: list[Mapping[str, object]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    t0 = time.monotonic()
    model_calls = 0
    query_calls = 0
    total_tool_chars = 0
    input_tokens = 0
    output_tokens = 0
    used_model = ""
    tool_actions: list[str] = []

    try:
        async with asyncio.timeout(budget.max_wall_seconds):
            for step in range(1, budget.max_model_calls + 1):
                remaining = budget.max_model_calls - step
                finalize_only = (
                    step >= budget.max_model_calls - 1
                    or query_calls >= budget.max_query_calls
                    or total_tool_chars >= budget.max_total_tool_chars
                    or input_tokens >= int(budget.max_input_tokens * 0.85)
                )
                if finalize_only:
                    messages.append({
                        "role": "user",
                        "content": (
                            "[系统预算收口] 查数预算已满，不再允许继续查询。请立即基于已获得的可复现数据，"
                            "调用 `submit_pattern` 提交 1 条严谨规律，或调用 `finish_study` 以 no_change/inconclusive 结束。"
                        ),
                    })
                elif step == max(2, budget.max_model_calls - 4):
                    messages.append({
                        "role": "user",
                        "content": f"[系统提示] 剩余最多 {remaining} 步模型调用，请尽快完成反例校验并收口提交。",
                    })

                if input_tokens >= budget.max_input_tokens and not finalize_only:
                    return StudyResult(
                        status="budget_exhausted",
                        outcome="inconclusive",
                        changed_files=[],
                        tool_actions=tool_actions,
                        pattern_ids=[],
                        model=used_model,
                        requested_reasoning_effort=requested_reasoning_effort,
                        effective_reasoning_effort=effective_reasoning_effort,
                        model_calls=model_calls,
                        query_calls=query_calls,
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        stop_reason="input_token_budget",
                        summary="达到单轮输入 token 预算上限，未改动规律本。",
                    )

                active_tools = FINALIZE_TOOLS if finalize_only else STUDY_TOOLS
                reply = await complete(messages, active_tools, budget.max_output_tokens_per_call)
                model_calls += 1
                if reply.model:
                    used_model = reply.model
                if reply.usage is not None:
                    input_tokens += int(reply.usage.input_tokens or 0)
                    output_tokens += int(reply.usage.output_tokens or 0)
                else:
                    input_tokens += _estimate_messages_tokens(messages)
                    output_tokens += max(1, len(reply.content) // 3)

                if not reply.calls:
                    if finalize_only:
                        return StudyResult(
                            status="complete",
                            outcome="inconclusive",
                            changed_files=[],
                            tool_actions=tool_actions,
                            pattern_ids=[],
                            model=used_model,
                            requested_reasoning_effort=requested_reasoning_effort,
                            effective_reasoning_effort=effective_reasoning_effort,
                            model_calls=model_calls,
                            query_calls=query_calls,
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            stop_reason="text_only_finalize",
                            summary=(reply.content or "本轮未提交规律变更。")[:200],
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
                        result_text = "ERROR: 参数不是合法 JSON，请修正后重试。"
                    elif call.name == "study_read":
                        if finalize_only or query_calls >= budget.max_query_calls:
                            result_text = "ERROR: 查数配额已用尽，请直接调用 submit_pattern 或 finish_study。"
                        else:
                            query_calls += 1
                            tool_actions.append("study_read")
                            result_text = await asyncio.to_thread(
                                _study_read,
                                workspace_root,
                                args.get("path"),
                                args.get("offset", 0),
                                args.get("limit", 100),
                                budget.max_tool_output_chars,
                            )
                    elif call.name == "study_python":
                        if finalize_only or query_calls >= budget.max_query_calls:
                            result_text = "ERROR: 查数配额已用尽，请直接调用 submit_pattern 或 finish_study。"
                        else:
                            query_calls += 1
                            tool_actions.append("study_python")
                            result_text = await asyncio.to_thread(
                                _study_python,
                                workspace_root,
                                args.get("code"),
                                timeout_s=budget.python_timeout_seconds,
                                max_chars=budget.max_tool_output_chars,
                            )
                    elif call.name == "submit_pattern":
                        ok, msg, changed_rels, pid = await asyncio.to_thread(
                            commit_pattern, watch_root, now.date(), args
                        )
                        if ok:
                            tool_actions.append(f"submit_pattern:{pid}")
                            return StudyResult(
                                status="complete",
                                outcome="updated",
                                changed_files=changed_rels,
                                tool_actions=tool_actions,
                                pattern_ids=[pid],
                                model=used_model,
                                requested_reasoning_effort=requested_reasoning_effort,
                                effective_reasoning_effort=effective_reasoning_effort,
                                model_calls=model_calls,
                                query_calls=query_calls,
                                input_tokens=input_tokens,
                                output_tokens=output_tokens,
                                stop_reason="submitted",
                                summary=msg,
                            )
                        result_text = f"ERROR: {msg}"
                    elif call.name == "finish_study":
                        out_kind = str(args.get("outcome") or "inconclusive")
                        if out_kind not in ("no_change", "inconclusive"):
                            out_kind = "inconclusive"
                        summary = _clean_field(args.get("summary") or "本轮无实质更新", 200)
                        tool_actions.append(f"finish_study:{out_kind}")
                        return StudyResult(
                            status="complete",
                            outcome=cast(Literal["no_change", "inconclusive"], out_kind),
                            changed_files=[],
                            tool_actions=tool_actions,
                            pattern_ids=[],
                            model=used_model,
                            requested_reasoning_effort=requested_reasoning_effort,
                            effective_reasoning_effort=effective_reasoning_effort,
                            model_calls=model_calls,
                            query_calls=query_calls,
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            stop_reason=out_kind,
                            summary=summary,
                        )
                    else:
                        result_text = f"ERROR: 不允许调用未授权工具 {call.name}"

                    total_tool_chars += len(result_text)
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": result_text})

            return StudyResult(
                status="budget_exhausted",
                outcome="inconclusive",
                changed_files=[],
                tool_actions=tool_actions,
                pattern_ids=[],
                model=used_model,
                requested_reasoning_effort=requested_reasoning_effort,
                effective_reasoning_effort=effective_reasoning_effort,
                model_calls=model_calls,
                query_calls=query_calls,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                stop_reason="max_model_calls",
                summary=f"达到最大步数（{budget.max_model_calls} 步，耗时 {round(time.monotonic() - t0, 1)}s）未提交变更。",
            )
    except TimeoutError:
        return StudyResult(
            status="timeout",
            outcome="inconclusive",
            changed_files=[],
            tool_actions=tool_actions,
            pattern_ids=[],
            model=used_model,
            requested_reasoning_effort=requested_reasoning_effort,
            effective_reasoning_effort=effective_reasoning_effort,
            model_calls=model_calls,
            query_calls=query_calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            stop_reason="wall_timeout",
            summary=f"研究执行超过 {int(budget.max_wall_seconds)}s 超时中止，未改动规律本。",
        )
    except Exception as error:
        logger.exception("[watch/study] 研究执行器异常")
        return StudyResult(
            status="error",
            outcome="error",
            changed_files=[],
            tool_actions=tool_actions,
            pattern_ids=[],
            model=used_model,
            requested_reasoning_effort=requested_reasoning_effort,
            effective_reasoning_effort=effective_reasoning_effort,
            model_calls=model_calls,
            query_calls=query_calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            stop_reason=type(error).__name__,
            summary=f"执行异常：{error}"[:200],
        )

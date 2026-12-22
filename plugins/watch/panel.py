"""值班面板的数据：全部从已有的日志、事件文件和账本现读，不另存一份。"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import cast

from plugins.ledger.contract import ContentPart, Message, MessageReader, Output, ToolCall, ToolResult
from plugins.models.contract import ModelCallStats
from plugins.ui.contract import PluginUiRpcInvalidRequest

from . import patterns as watch_patterns, questions, recent
from .events import Event, clip, read_day
from .watcher import ModelStats

_VERDICT = re.compile(r"^- (\d\d:\d\d) #(\S+) \[(.+?)\] (.*?) → (wake|inbox|log)(?:｜(.*?))?（[^（）]*）$")
_ROUND = re.compile(r"^- (\d\d:\d\d) (.+?)：(.+?)（会话 (\S+)）$")
_FAILURE = re.compile(r"^- (\d\d:\d\d) 模型失败：(.*)$")
_MEMORY = re.compile(r"^- (\d\d:\d\d) 记忆改动：([+-]) (.*)$")
_NOTE = re.compile(r"^- (\d\d:\d\d) (.*)$")
_WATCHER_USAGE = re.compile(
    r"^- (\d\d:\d\d) 值班模型：(.+?)｜(\d+) 次｜(?:(用量未知)|输入 (\d+)(?:（命中 (\d+)(?:/(\d+))?）)?｜输出 (\d+))$"
)
_METRICS_SNAP = re.compile(r"^- `?(\d{4}-\d{2}-\d{2})`?[：:]\s*(.+)$")
_DONE_LEDGER = re.compile(r"^- (\d{4}-\d{2}-\d{2}) \[(.)\] (.*) → (\S+)$")
_SAID_ENTRY = re.compile(r"^(\S+) (\d\d-\d\d) (\d\d):\d\d「(.*)」$")
_UNSEEN_ENTRY = re.compile(r"^- (\d{4}-\d{2}-\d{2}) (?:\[(\d{4}-\d\d-\d\d \d\d:\d\d)\] )?#(\S+) \[([^\]]+)\] (.*)$")
_CHANGE_HEAD = re.compile(r"^## (\d{4}-\d{2}-\d{2})\b")
_TRY_FIELD = re.compile(r"(?:^|[｜；;\n])\s*(我在试|预期验证|截止前检查|退出条件|已递)[：:]\s*")
_CHECK_VISITS = re.compile(r"去了 (\d+) 轮")
_LEDGER_TAG_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_LEDGER_KINDS = frozenset((questions.GUESS, questions.CHECK, questions.SAID, questions.CHANGE, questions.TRY, questions.JOIN))
_ONCE_TAG = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d$")
_ORDER_TAG = re.compile(r"^\[([^\]]+)\]\s*")
_ORDER_LEAD = re.compile(r"^到点(?:叫我|查看|提醒)[：:]\s*")
_ORDER_TITLE_SPLIT = re.compile(r"[，。；（]")

# 宿主 ui@release/queries.py 对单次插件 UI RPC 的硬上限为 192 KiB；这里留出 64 KiB 安全余量。
RPC_SOFT_BUDGET = 128 * 1024
ALLOWED_PANEL_FILES = frozenset(("WATCH.md", "notes.md", "inbox.md", "questions.md"))


def json_bytes(value: object) -> int:
    """与宿主 ui/queries.py 保持一致的 UTF-8 JSON 字节计量。"""
    return len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    )


def parse_panel_file_name(payload: Mapping[str, object]) -> str:
    raw = payload.get("name")
    if not isinstance(raw, str) or raw not in ALLOWED_PANEL_FILES:
        raise PluginUiRpcInvalidRequest("文件名无效或不在允许列表中")
    return raw


def parse_pattern_id(payload: Mapping[str, object]) -> str:
    raw = payload.get("id")
    if not isinstance(raw, str) or not raw.strip() or len(raw.strip()) > 64:
        raise PluginUiRpcInvalidRequest("规律 id 无效")
    return raw.strip()


def parse_optional_str(payload: Mapping[str, object], key: str, *, max_len: int = 128) -> str | None:
    raw = payload.get(key)
    if raw is None:
        return None
    if not isinstance(raw, str) or len(raw) > max_len:
        raise PluginUiRpcInvalidRequest(f"{key} 必须是有效字符串")
    return raw


# 一天的值班记录按轮次归拢：同一分钟写下的判断、值班用量、模型失败和主 Agent 的回合是同一轮。
def read_ticks(root: Path, day: date) -> list[dict[str, object]]:
    path = root / "log" / f"{day:%Y-%m-%d}.md"
    ticks: dict[str, dict[str, list[dict[str, object]]]] = {}
    watcher: dict[str, dict[str, ModelStats]] = {}
    rounds: dict[str, dict[str, object]] = {}
    for text in path.read_text(encoding="utf-8").splitlines() if path.exists() else ():
        if match := _VERDICT.match(text):
            at, event_id, source, title, to, why = match.groups()
            row, item = "verdicts", dict[str, object](id=event_id, source=source, title=title, to=to, why=why or "")
        elif match := _ROUND.match(text):
            at, label, status, session = match.groups()
            if session in rounds:
                # 同一个会话先记"进行中"、结束时再记一行：只留一行，状态取后面那次
                rounds[session]["status"] = status
                continue
            row, item = "rounds", dict[str, object](label=label, status=status, session=session)
            rounds[session] = item
        elif match := _MEMORY.match(text):
            at, row, item = match.group(1), "memory", dict[str, object](mark=match.group(2), text=match.group(3))
        elif match := _FAILURE.match(text):
            at, row, item = match.group(1), "failures", dict[str, object](text=match.group(2))
        elif match := _WATCHER_USAGE.match(text):
            at = match.group(1)
            ticks.setdefault(at, {"verdicts": [], "rounds": [], "failures": [], "memory": [], "notes": []})
            stat = _parse_watcher_usage(match)
            bucket = watcher.setdefault(at, {})
            if stat.model in bucket:
                bucket[stat.model].merge(stat)
            else:
                bucket[stat.model] = stat
            continue
        elif match := _NOTE.match(text):
            at, note_text = match.groups()
            if note_text.startswith("回看的一行："):
                existing_rounds = ticks.get(at, {}).get("rounds", [])
                target = next((r for r in reversed(existing_rounds) if str(r.get("label", "")).startswith("回看一行")), None)
                if target is not None:
                    target["question_note"] = note_text.removeprefix("回看的一行：")
                    continue
            row, item = "notes", dict[str, object](text=note_text)
        else:
            continue
        ticks.setdefault(at, {"verdicts": [], "rounds": [], "failures": [], "memory": [], "notes": []})[row].append(item)
    return [
        {"at": at, **rows, "watcher": [item.to_dict() for item in watcher.get(at, {}).values()]}
        for at, rows in sorted(ticks.items())
    ]


def _parse_watcher_usage(match: re.Match[str]) -> ModelStats:
    _, model, raw_calls, unknown, raw_in, raw_hit, raw_hit_in, raw_out = match.groups()
    calls = int(raw_calls)
    if unknown:
        return ModelStats(model=model, calls=calls)
    input_tokens = int(raw_in)
    output_tokens = int(raw_out)
    if raw_hit is None:
        return ModelStats(model=model, calls=calls, input_tokens=input_tokens, output_tokens=output_tokens, reported_calls=calls)
    hit_tokens = int(raw_hit)
    hit_input_tokens = int(raw_hit_in) if raw_hit_in is not None else input_tokens
    return ModelStats(
        model=model, calls=calls, input_tokens=input_tokens, hit_tokens=hit_tokens,
        hit_input_tokens=hit_input_tokens, output_tokens=output_tokens,
        reported_calls=calls, cache_reported_calls=calls,
    )


def _as_int(value: object) -> int:
    return value if isinstance(value, int) else 0


def summarize_stats(items: Iterable[Mapping[str, object]]) -> dict[str, object]:
    grouped: dict[str, ModelStats] = {}
    total = ModelStats("total")
    for raw in items:
        model = str(raw["model"])
        stat = ModelStats(
            model=model,
            calls=_as_int(raw.get("calls")),
            input_tokens=_as_int(raw.get("input_tokens")),
            hit_tokens=_as_int(raw.get("hit_tokens")),
            hit_input_tokens=_as_int(raw.get("hit_input_tokens")),
            output_tokens=_as_int(raw.get("output_tokens")),
            reported_calls=_as_int(raw.get("reported_calls")),
            cache_reported_calls=_as_int(raw.get("cache_reported_calls")),
        )
        if model in grouped:
            grouped[model].merge(stat)
        else:
            grouped[model] = stat
        total.merge(stat)
    return {"models": [item.to_dict() for item in grouped.values()], "total": total.to_dict()}


def read_day_usage(
    root: Path, day: date, reader_for: Callable[[str], MessageReader], call_stats: Callable[[str], ModelCallStats],
) -> tuple[list[dict[str, object]], dict[str, object]]:
    ticks = read_ticks(root, day)
    watcher_items: list[Mapping[str, object]] = []
    agent_items: list[Mapping[str, object]] = []
    for tick in ticks:
        raw_watcher = tick.pop("watcher", None)
        if isinstance(raw_watcher, list):
            for entry in raw_watcher:
                if isinstance(entry, Mapping):
                    watcher_items.append(entry)
        raw_rounds = tick["rounds"]
        if isinstance(raw_rounds, list):
            for round_item in raw_rounds:
                if not isinstance(round_item, dict):
                    continue
                messages = read_tail_messages(reader_for(str(round_item["session"])), 5)
                usage = _collect_usage(messages, call_stats)
                steps = _read_steps(messages, lambda _binding: "")
                # 回合收尾时它自己写的那段话就是这一轮的交代；列表里直接给出来，不用点进去才知道做了什么。
                round_item["said"] = next((step["text"] for step in reversed(steps) if step["kind"] == "text"), "")
                round_item["steps"] = sum(step["kind"] == "call" for step in steps)
                round_item["left"] = read_left(messages)
                models = usage.get("models")
                if isinstance(models, list):
                    for entry in models:
                        if isinstance(entry, Mapping):
                            agent_items.append(entry)
    return ticks, {"watcher": summarize_stats(watcher_items), "agent": summarize_stats(agent_items)}


# 每个报过状态的来源一行：一段是相邻两条状态事件之间的时间，文字是事件原文。前一天最后一条带到当天零点。
def read_lanes(root: Path, day: date) -> list[dict[str, object]]:
    lanes: dict[str, list[dict[str, str]]] = {}
    carried: dict[str, Event] = {}
    for event in read_day(root, day - timedelta(days=1)):
        if event.state:
            carried[event.source] = event
    for source, event in carried.items():
        lanes[source] = [{"at": "00:00", "text": _state_text(event), "since": event.at}]
    for event in read_day(root, day):
        if event.state:
            lanes.setdefault(event.source, []).append({"at": event.at[11:16], "text": _state_text(event), "since": event.at})
    return [{"source": source, "segments": segments} for source, segments in sorted(lanes.items())]


def _state_text(event: Event) -> str:
    return clip(" — ".join(part for part in (event.title, event.text) if part), 200)


# 主对话当天的往来：用户说话和主动消息各在什么时刻。
def read_talk(reader: MessageReader, day: date, now: datetime) -> list[dict[str, str]]:
    hours = int((now - datetime.combine(day, datetime.min.time(), now.tzinfo)).total_seconds() // 3600) + 1
    rows: list[dict[str, str]] = []
    for turn in recent.read_turns(reader, now, hours=hours, scan=3000):
        local = turn.at.astimezone(now.tzinfo)
        if local.date() == day and turn.kind != "reply":
            rows.append({"at": f"{local:%H:%M}", "kind": turn.kind, "text": clip(turn.text, 400)})
    return rows


def read_tail_messages(reader: MessageReader, pages: int = 5) -> list[Message]:
    try:
        page = reader.read_tail(limit=200)
    except KeyError:
        return []
    messages = list(page.messages)
    while page.has_more and pages > 1 and page.messages:
        page, pages = reader.read_tail(before_seq=page.messages[0].seq, through_seq=page.through_seq, limit=200), pages - 1
        messages[:0] = page.messages
    return messages


def _collect_usage(messages: Iterable[Message], call_stats: Callable[[str], ModelCallStats]) -> dict[str, object]:
    grouped: dict[str, ModelStats] = {}
    total = ModelStats("total")
    for message in messages:
        body = message.body
        if not isinstance(body, Output):
            continue
        for part in body.parts:
            if not (isinstance(part, ContentPart) and part.kind == "model.facts" and isinstance(part.value, Mapping)):
                continue
            call_id = part.value.get("call_record_id")
            if not isinstance(call_id, str) or not call_id:
                continue
            try:
                stats = call_stats(call_id)
            except (KeyError, ValueError):
                continue
            bucket = grouped.get(stats.model)
            if bucket is None:
                bucket = grouped[stats.model] = ModelStats(stats.model)
            bucket.add(stats.usage)
            total.add(stats.usage)
    return {"models": [item.to_dict() for item in grouped.values()], "total": total.to_dict()}


# 主 Agent 一个后台回合里的动线：按顺序列出工具调用、每次的结果摘要，以及它最后写下的话。
def read_round_detail(
    reader: MessageReader, name: Callable[[str], str], call_stats: Callable[[str], ModelCallStats], pages: int = 5,
) -> tuple[list[dict[str, str]], dict[str, object]]:
    messages = read_tail_messages(reader, pages)
    return _read_steps(messages, name), _collect_usage(messages, call_stats)


def read_round_detail_page(
    reader: MessageReader,
    name: Callable[[str], str],
    call_stats: Callable[[str], ModelCallStats],
    *,
    offset: int = 0,
    limit: int = 120,
    max_bytes: int = RPC_SOFT_BUDGET,
    pages: int = 5,
) -> dict[str, object]:
    """按统一字节预算分页返回回合步骤，防止超长回合突破 192 KiB RPC 上限。"""
    steps, usage = read_round_detail(reader, name, call_stats, pages=pages)
    total = len(steps)
    off = max(0, min(offset, total))
    lim = max(1, min(limit, 200))
    selected: list[dict[str, str]] = []
    resp: dict[str, object] = {
        "steps": selected,
        "usage": usage if off == 0 else {},
        "total": total,
        "offset": off,
        "next_offset": None,
    }
    for step in steps[off : off + lim]:
        candidate = dict(step)
        selected.append(candidate)
        resp["next_offset"] = off + len(selected) if off + len(selected) < total else None
        if json_bytes(resp) > max_bytes:
            if len(selected) > 1:
                selected.pop()
                resp["next_offset"] = off + len(selected) if off + len(selected) < total else None
                break
            # 单条步骤超大：收紧文本长度确保游标能前进且不超预算
            candidate["text"] = clip(candidate.get("text", ""), 300)
            if "result" in candidate:
                candidate["result"] = clip(candidate.get("result", ""), 120)
            resp["next_offset"] = off + len(selected) if off + len(selected) < total else None
            break
    return resp


def _read_steps(messages: Iterable[Message], name: Callable[[str], str]) -> list[dict[str, str]]:
    steps: list[dict[str, str]] = []
    for message in messages:
        body = message.body
        if isinstance(body, Output):
            for part in body.parts:
                if isinstance(part, ToolCall):
                    steps.append({"kind": "call", "tool": name(part.binding_id), "text": clip(_plain(part.arguments), 300)})
                elif isinstance(part, ContentPart) and part.kind == "text" and str(part.value).strip():
                    steps.append({"kind": "text", "tool": "", "text": str(part.value).strip()[:2400]})
        elif isinstance(body, ToolResult) and steps and steps[-1]["kind"] == "call":
            text = _output(" ".join(str(part.value) for part in body.parts if part.kind == "text"))
            steps[-1]["result"] = ("" if body.outcome == "success" else f"[{body.outcome}] ") + clip(" ".join(text.split()), 200)
    return steps


_MUTATING_ACTIONS = frozenset((
    "save",
    "configure",
    "remove",
    "delete",
    "materialize",
    "dispatch_watch",
    "add",
    "create",
    "update",
    "edit",
    "upsert",
    "use",
    "enable",
    "disable",
    "pause",
    "resume",
    "subscribe",
    "unsubscribe",
    "set",
    "install",
    "reload",
))

_REDIRECT_TARGET = re.compile(r"(?<![0-9&])(?:1?>>?|>\|)\s*['\"]?([^'\"\s;|&]+)")
_TEE_TARGETS = re.compile(r"\btee\b((?:\s+-[a-zA-Z]+)*)((?:\s+[^|;&\n]+)+)")
_INPLACE_OR_FS_WRITE = re.compile(
    r"(?:"
    r"\bsed\b[^\n;|&]*\s-i\b"
    r"|\bperl\b[^\n;|&]*\s-[a-zA-Z]*i\b"
    r"|\b(?:mv|cp|rm|truncate|patch|install)\b"
    r"|\bdd\b[^\n;|&]*\bof="
    r"|\bgit\s+(?:checkout|restore|reset|apply|revert)\b"
    r"|\b(?:write_text|write_bytes|writelines|writeFile|writeFileSync)\b"
    r"|(?<![.\w])open\([^)]*(?:,\s*(?:mode\s*=\s*)?|\bmode\s*=\s*)['\"][^'\"]*[wax+]"
    r"|\.open\(\s*(?:mode\s*=\s*)?['\"][^'\"]*[wax+]"
    r"|\b(?:shutil\.(?:move|copy\w*)|os\.(?:replace|remove|unlink|rename))\b"
    r"|\binplace\s*=\s*True\b"
    r")"
)
_SHELL_SEG_SPLIT = re.compile(r"(?:&&|\|\||[;\n])")


def shell_command_may_write(command: str, rel_path: str) -> bool:
    """正向判断单条 shell 命令是否可能写入目标文件，避免 cat/grep/python 只读命令被误判为写入。"""
    if not command or not rel_path:
        return False
    basename = Path(rel_path).name
    targets = {rel_path, basename}
    mentions_target = any(t in command for t in targets)

    def _matches_target(token: str) -> bool:
        cleaned = token.strip("'\"")
        if not cleaned or cleaned == "/dev/null" or cleaned.startswith("&"):
            return False
        if any(t in cleaned for t in targets):
            return True
        # 若重定向目标本身是变量展开且命令文本提及了该文件，则保守认为可能写入
        return "$" in cleaned and mentions_target

    for match in _REDIRECT_TARGET.finditer(command):
        if _matches_target(match.group(1)):
            return True

    for match in _TEE_TARGETS.finditer(command):
        for token in match.group(2).split():
            if token.startswith("-"):
                continue
            if _matches_target(token):
                return True

    if mentions_target:
        for segment in _SHELL_SEG_SPLIT.split(command):
            if not _INPLACE_OR_FS_WRITE.search(segment):
                continue
            if any(t in segment for t in targets) or "$" in segment:
                return True

    return False


def _mutating_tool_tag(call: ToolCall) -> str:
    args = call.arguments
    action = str(args.get("action") or "").strip().lower()
    if not action or action not in _MUTATING_ACTIONS:
        return ""
    # phone_pipeline: dispatch_watch 默认 dry_run=True（仅预览），只有显式 dry_run=False 才算真实写入
    if any(key in args for key in ("module_id", "view_id", "emit_to_watch", "auto_materialize", "rebuild")):
        if action == "dispatch_watch" and args.get("dry_run", True) is not False:
            return ""
        return f"phone_pipeline:{action}"
    if any(key in args for key in ("rule_id", "rule")):
        return f"device_subscribe:{action}"
    if any(key in args for key in ("feed_id", "source_id", "script_id", "feed_url", "script", "source_type")):
        return f"feed:{action}"
    if action in ("subscribe", "unsubscribe", "pause", "resume", "update") and any(
        key in args for key in ("name", "url")
    ):
        return f"feed:{action}"
    if action in ("save", "use") and any(key in args for key in ("name", "code", "version")):
        return f"feed:{action}"
    return ""


def _successful_calls(messages: Iterable[Message]) -> list[ToolCall]:
    calls: dict[tuple[str, int], ToolCall] = {}
    done: list[ToolCall] = []
    for message in messages:
        body = message.body
        if isinstance(body, Output):
            calls.update({(message.message_id, index): part for index, part in enumerate(body.parts) if isinstance(part, ToolCall)})
        elif isinstance(body, ToolResult) and body.outcome == "success":
            call = calls.get((body.call_ref.message_id, body.call_ref.part_index))
            text = " ".join(str(part.value) for part in body.parts if part.kind == "text")
            if call is not None and not text.startswith("错误"):
                done.append(call)
    return done


def _normalize_workspace_rel(raw_path: str, workspace_root: Path) -> str:
    candidate = Path(raw_path)
    if candidate.is_absolute():
        try:
            return candidate.resolve().relative_to(workspace_root.resolve()).as_posix()
        except ValueError:
            pass
    posix = raw_path.replace("\\", "/")
    for marker in ("watch/", "memory/"):
        idx = posix.find(marker)
        if idx != -1:
            return posix[idx:]
    return posix.lstrip("./")


def read_session_mutations(
    messages: Iterable[Message],
    workspace_root: Path,
) -> tuple[set[str], set[str], list[str]]:
    """提取单个会话自身成功执行的文件写操作（相对 workspace）、shell 命令与非文件变更工具调用，用于消除并发归因错乱。"""
    edited_rel: set[str] = set()
    shell_cmds: set[str] = set()
    tool_actions: list[str] = []
    for call in _successful_calls(messages):
        args = call.arguments
        path = args.get("path")
        new = args.get("new_text", args.get("content"))
        if isinstance(path, str) and isinstance(new, str):
            edited_rel.add(_normalize_workspace_rel(path, workspace_root))
        command = args.get("command")
        if isinstance(command, str) and command.strip():
            shell_cmds.add(command)
        tag = _mutating_tool_tag(call)
        if tag and tag not in tool_actions:
            tool_actions.append(tag)
    return edited_rel, shell_cmds, tool_actions


# 一个回合留下了什么：对用户说的话和改过的文件。只看成功的调用，按参数的形状认，不认具体是哪个工具。
def read_left(messages: Iterable[Message]) -> list[dict[str, str]]:
    left: list[dict[str, str]] = []
    for call in _successful_calls(messages):
        item = _left_item(call.arguments)
        if item is not None and item not in left:
            left.append(item)
    return left


# 列表记号和行首的方括号标记是文件的格式，不是内容。
def _bare(line: str) -> str:
    return re.sub(r"^\s*(?:[-*#]+\s*)?(?:\[[^\]]*\]\s*)*", "", line)


def _left_item(arguments: Mapping[str, object]) -> dict[str, str] | None:
    if isinstance(arguments.get("message"), str) and "target_chat_id" in arguments:
        return {"kind": "said", "text": str(arguments["message"])[:2400]}
    path = arguments.get("path")
    new = arguments.get("new_text", arguments.get("content"))
    if not isinstance(path, str) or not isinstance(new, str) or path.endswith("inbox.md"):
        return None
    old = str(arguments.get("old_text") or "").splitlines()
    added = [_bare(line) for line in new.splitlines() if line.strip() and line not in old]
    removed = [_bare(line) for line in old if line.strip() and line not in new.splitlines()]
    text = "；".join(added[:2]) if added else "删去：" + "；".join(removed[:2]) if removed else ""
    kind = "rule" if path.endswith(("WATCH.md", "cases.md")) else "note" if path.endswith("notes.md") else "memory" if "memory/" in path else "file"
    return {"kind": kind, "text": clip(text, 140), "path": path.rsplit("/", 1)[-1]}


# 工具结果常是一个 JSON 对象：有 output 字段就只取它，读起来是命令的输出而不是一层包装。
def _output(text: str) -> str:
    try:
        value = json.loads(text)
    except ValueError:
        return text
    return str(value["output"]) if isinstance(value, dict) and isinstance(value.get("output"), str) else text


def _plain(arguments: Mapping[str, object]) -> str:
    return "  ".join(f"{key}={' '.join(str(value).split())}" for key, value in arguments.items())


def parse_day(payload: Mapping[str, object], today: date) -> date:
    raw = payload.get("date")
    if raw is None:
        return today
    try:
        return date.fromisoformat(str(raw))
    except ValueError as error:
        raise PluginUiRpcInvalidRequest("date 需要是 YYYY-MM-DD") from error


def parse_session(payload: Mapping[str, object]) -> str:
    session = str(payload.get("session") or "")
    if not session.startswith("programmatic:watch-"):
        raise PluginUiRpcInvalidRequest("只能读取值班自己的后台会话")
    return session


def has_day_ticks(root: Path, day: date) -> bool:
    path = root / "log" / f"{day:%Y-%m-%d}.md"
    if not path.exists():
        return False
    for text in path.read_text(encoding="utf-8").splitlines():
        if (
            _VERDICT.match(text)
            or _ROUND.match(text)
            or _MEMORY.match(text)
            or _FAILURE.match(text)
            or _WATCHER_USAGE.match(text)
        ):
            return True
    return False


def read_status(root: Path, day: date, reader: MessageReader | None, now: datetime) -> dict[str, object]:
    if not has_day_ticks(root, day):
        return {"has_ticks": False, "said": 0}
    talk = read_talk(reader, day, now) if reader is not None else []
    said = sum(1 for row in talk if row.get("kind") == "push")
    return {"has_ticks": True, "said": said}


def compact_ticks_for_day(ticks: Iterable[Mapping[str, object]]) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    log_seq = 0
    for tick in ticks:
        raw_verdicts = tick.get("verdicts")
        verdicts = raw_verdicts if isinstance(raw_verdicts, list) else []
        compacted: list[dict[str, object]] = []
        run_count = 0
        run_start = log_seq
        run_sources: dict[str, int] = {}

        def flush_run() -> None:
            nonlocal run_count, run_start, run_sources
            if not run_count:
                return
            compacted.append({
                "to": "log_summary",
                "count": run_count,
                "sources": dict(run_sources),
                "from_seq": run_start,
                "to_seq": log_seq,
            })
            run_count = 0
            run_sources = {}

        for item in verdicts:
            if not isinstance(item, Mapping):
                continue
            if item.get("to") == "log":
                if not run_count:
                    run_start = log_seq
                src = str(item.get("source") or "unknown")
                run_sources[src] = run_sources.get(src, 0) + 1
                run_count += 1
                log_seq += 1
            else:
                flush_run()
                compacted.append(dict(item))
        flush_run()
        copied = dict(tick)
        copied["verdicts"] = compacted
        out.append(copied)
    return out


def read_log_verdicts(
    root: Path,
    day: date,
    *,
    start: int | None = None,
    end: int | None = None,
    offset: int = 0,
    limit: int = 200,
    max_bytes: int = 128 * 1024,
) -> dict[str, object]:
    path = root / "log" / f"{day:%Y-%m-%d}.md"
    logs: list[dict[str, str]] = []
    for text in path.read_text(encoding="utf-8").splitlines() if path.exists() else ():
        match = _VERDICT.match(text)
        if not match:
            continue
        at, event_id, source, title, to, why = match.groups()
        if to == "log":
            logs.append({"at": at, "id": event_id, "source": source, "title": title, "why": why or ""})

    total_logs = len(logs)
    lo = 0 if start is None else max(0, min(start, total_logs))
    hi = total_logs if end is None else max(lo, min(end, total_logs))
    selected = list(reversed(logs[lo:hi]))
    total = len(selected)
    off = max(0, min(offset, total))
    lim = max(1, min(limit, 200))

    items: list[dict[str, str]] = []
    resp: dict[str, object] = {
        "items": items,
        "total": total,
        "offset": off,
        "next_offset": None,
    }
    for row in selected[off:off + lim]:
        candidate = dict(row)
        items.append(candidate)
        resp["next_offset"] = off + len(items) if off + len(items) < total else None
        if json_bytes(resp) > max_bytes:
            if len(items) > 1:
                items.pop()
                resp["next_offset"] = off + len(items) if off + len(items) < total else None
                break
            candidate["title"] = clip(candidate["title"], 240)
            candidate["why"] = clip(candidate["why"], 240)
            while json_bytes(resp) > max_bytes and (len(candidate["title"]) > 24 or len(candidate["why"]) > 24):
                candidate["title"] = clip(candidate["title"], max(24, len(candidate["title"]) // 2))
                candidate["why"] = clip(candidate["why"], max(24, len(candidate["why"]) // 2))
            resp["next_offset"] = off + len(items) if off + len(items) < total else None
            break

    return resp


def parse_int_arg(
    payload: Mapping[str, object],
    key: str,
    *,
    default: int | None = None,
    minimum: int = 0,
    maximum: int | None = None,
) -> int | None:
    raw = payload.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise PluginUiRpcInvalidRequest(f"{key} 必须是整数")
    value = cast(int, raw)
    if value < minimum or (maximum is not None and value > maximum):
        raise PluginUiRpcInvalidRequest(f"{key} 超出允许范围")
    return value


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _split_top_level(text: str, sep: str = "；") -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in text:
        if ch in "（(":
            depth += 1
        elif ch in "）)" and depth > 0:
            depth -= 1
        if ch == sep and depth == 0:
            item = "".join(buf).strip().rstrip("。")
            if item:
                parts.append(item)
            buf.clear()
            continue
        buf.append(ch)
    tail = "".join(buf).strip().rstrip("。")
    if tail:
        parts.append(tail)
    return parts


def _split_clause(clause: str) -> dict[str, str]:
    if clause.endswith("）") and "（" in clause:
        depth = 0
        split_at = -1
        for idx in range(len(clause) - 1, -1, -1):
            ch = clause[idx]
            if ch == "）":
                depth += 1
            elif ch == "（":
                depth -= 1
                if depth == 0:
                    split_at = idx
                    break
        if split_at > 0:
            return {"head": clause[:split_at].strip(), "detail": clause[split_at + 1 : -1].strip()}
    return {"head": clause, "detail": ""}


def _parse_metrics(lines: Iterable[str]) -> dict[str, object]:
    defs: list[dict[str, str]] = []
    snapshots: list[dict[str, object]] = []
    for raw in lines:
        line = raw.strip()
        if not line.startswith("- "):
            continue
        if snap := _METRICS_SNAP.match(line):
            clauses = [_split_clause(c) for c in _split_top_level(snap.group(2))]
            snapshots.append({"date": snap.group(1), "text": snap.group(2), "clauses": clauses})
            continue
        body = line[2:].strip()
        left, _, guard = body.partition("→ 看住那一头的数：")
        name_match = re.match(r"^\*\*(.+?)\*\*[：:]?\s*(.*)$", left.strip())
        name = name_match.group(1) if name_match else left.split("（", 1)[0].split("｜", 1)[0].strip()
        rest = name_match.group(2).strip() if name_match else left.strip()
        defs.append({"name": name, "detail": rest, "guard": guard.strip().rstrip("。"), "raw": body})
    snapshots.reverse()
    return {"defs": defs, "snapshots": snapshots[:5]}


def _is_ledger_row(line: str) -> bool:
    stripped = line.lstrip()
    if not stripped.startswith("- ["):
        return False
    return bool(_LEDGER_TAG_DAY.search(stripped)) or any(f"[{kind}]" in stripped for kind in _LEDGER_KINDS)


def _split_try_parts(text: str) -> list[dict[str, str]]:
    matches = list(_TRY_FIELD.finditer(text))
    if not matches:
        return []
    parts: list[dict[str, str]] = []
    lead = text[: matches[0].start()].strip("｜；; ")
    if lead:
        parts.append({"label": "主题", "value": lead})
    for idx, match in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        value = text[match.end() : end].strip("｜；; ")
        if value:
            parts.append({"label": match.group(1), "value": value})
    return parts


def _parse_changes(content: str) -> list[dict[str, object]]:
    blocks: list[dict[str, object]] = []
    current: dict[str, object] | None = None
    section = ""
    for raw in content.splitlines():
        line = raw.strip()
        if head := _CHANGE_HEAD.match(line):
            current = {"date": head.group(1), "before": [], "after": []}
            blocks.append(current)
            section = ""
        elif current is None:
            continue
        elif line.startswith("改之前"):
            section = "before"
        elif line.startswith("改之后"):
            section = "after"
        elif line and section in ("before", "after"):
            bucket = cast(list[str], current[section])
            bucket.append(line)
    blocks.reverse()
    return blocks[:10]


def _parse_unseen(content: str) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for raw in content.splitlines():
        line = raw.strip()
        if not line.startswith("- "):
            continue
        if match := _UNSEEN_ENTRY.match(line):
            items.append({
                "date": match.group(1),
                "at": match.group(2) or "",
                "id": match.group(3),
                "source": match.group(4),
                "text": match.group(5).strip(),
            })
        else:
            items.append({"date": "", "at": "", "id": "", "source": "", "text": line[2:].strip()})
    items.reverse()
    return items


def _parse_archive_ledger(content: str) -> dict[str, object]:
    items: list[dict[str, str]] = []
    by_result: dict[str, int] = {}
    for raw in content.splitlines():
        if match := _DONE_LEDGER.match(raw.strip()):
            result = match.group(4)
            by_result[result] = by_result.get(result, 0) + 1
            items.append({"date": match.group(1), "kind": match.group(2), "text": match.group(3).strip(), "result": result})
    items.reverse()
    return {"total": len(items), "by_result": by_result, "items": items[:30]}


def _parse_active_and_own(root: Path, today: date) -> tuple[list[str], list[dict[str, object]]]:
    q_text = _read_text(root / "questions.md")
    own_lines: list[str] = []
    ledger_lines: list[str] = []
    in_own = False
    for line in q_text.splitlines():
        if line.startswith("#"):
            in_own = "我在数的" in line
            continue
        if in_own and not _is_ledger_row(line):
            own_lines.append(line)
        else:
            ledger_lines.append(line)

    parsed_rows = questions.parse("\n".join(ledger_lines))
    deduped: dict[tuple[str, str, str], dict[str, object]] = {}
    for row in parsed_rows:
        due = row.day.isoformat() if row.day else ""
        key = (row.kind, due, row.text)
        if key in deduped:
            existing = deduped[key]
            existing["count"] = _as_int(existing["count"]) + 1
            existing["looks"] = max(_as_int(existing["looks"]), row.looks)
            continue
        entry: dict[str, object] = {
            "kind": row.kind,
            "due": due,
            "days_left": (row.day - today).days if row.day else None,
            "looks": row.looks,
            "count": 1,
            "text": row.text,
            "verdict": row.verdict,
        }
        if row.kind == questions.CHECK:
            if m_visits := _CHECK_VISITS.search(row.text):
                entry["visits"] = int(m_visits.group(1))
        elif row.kind == questions.TRY:
            if parts := _split_try_parts(row.text):
                entry["parts"] = parts
        deduped[key] = entry
    return own_lines, list(deduped.values())


def _parse_waiting_rows(root: Path, today: date) -> list[dict[str, object]]:
    waiting_rows = questions.parse(_read_text(root / questions.WAITING))
    waiting: list[dict[str, object]] = []
    for row in waiting_rows:
        item: dict[str, object] = {
            "kind": row.kind,
            "due": row.day.isoformat() if row.day else "",
            "days_left": (row.day - today).days if row.day else None,
            "text": row.text,
        }
        if match := _SAID_ENTRY.match(row.text):
            item["who"] = match.group(1)
            item["at"] = f"{match.group(2)} {match.group(3)}"
            item["head"] = match.group(4)
        waiting.append(item)
    return waiting


def _count_inbox_items(content: str) -> int:
    return sum(1 for raw in content.splitlines() if raw.strip().startswith("- "))


def read_panel_counts(root: Path, today: date) -> dict[str, object]:
    """轻量读取侧栏徽标与紧凑视图所需的账本/待看计数（不读 patterns.md / archive.md / changes.md）。"""
    _, active = _parse_active_and_own(root, today)
    waiting = _parse_waiting_rows(root, today)
    unseen = _parse_unseen(_read_text(root / "unseen.md"))
    inbox_count = _count_inbox_items(_read_text(root / "inbox.md"))
    counts = {
        "guess": sum(1 for row in active if row["kind"] == questions.GUESS),
        "try": sum(1 for row in active if row["kind"] == questions.TRY),
        "check": sum(1 for row in active if row["kind"] == questions.CHECK),
        "say": sum(1 for row in active if row["kind"] == questions.SAID),
        "change": sum(1 for row in active if row["kind"] == questions.CHANGE),
        "join": sum(1 for row in active if row["kind"] == questions.JOIN),
        "waiting": len(waiting),
        "unseen": len(unseen),
        "total_active": len(active),
    }
    return {"counts": counts, "inbox_count": inbox_count}


def read_upcoming_orders(
    root: Path,
    today: date,
    now_hhmm: str,
    *,
    max_items: int = 30,
) -> list[dict[str, str]]:
    """提取 WATCH.md 中今日尚未到点的一次性叫醒嘱托摘要，供「这一天」顶部展示。"""
    content = _read_text(root / "WATCH.md")
    if not content:
        return []
    today_prefix = today.isoformat()
    in_wake = False
    upcoming: list[dict[str, str]] = []
    for raw in content.splitlines():
        if raw.startswith("## "):
            in_wake = "叫醒" in raw
            continue
        if not in_wake or not raw.startswith("- "):
            continue
        rest = raw[2:]
        tags: list[str] = []
        while match := _ORDER_TAG.match(rest):
            tags.append(match.group(1))
            rest = rest[match.end() :]
        at = next((tag for tag in tags if _ONCE_TAG.fullmatch(tag)), None)
        if at is None or not at.startswith(today_prefix) or at[11:] <= now_hhmm:
            continue
        rest = _ORDER_LEAD.sub("", rest).strip()
        colon = -1
        for idx, ch in enumerate(rest):
            if ch in "：:":
                colon = idx
                break
        if 0 < colon <= 18:
            title = rest[:colon]
        else:
            title = _ORDER_TITLE_SPLIT.split(rest, maxsplit=1)[0]
        upcoming.append({"at": at, "title": clip(title.strip(), 200)})
    upcoming.sort(key=lambda item: item["at"], reverse=True)
    return upcoming[:max_items]


def read_ledger(root: Path, today: date) -> dict[str, object]:
    own_lines, active = _parse_active_and_own(root, today)
    waiting = _parse_waiting_rows(root, today)
    unseen = _parse_unseen(_read_text(root / "unseen.md"))
    changes = _parse_changes(_read_text(root / questions.CHANGES))
    archive = _parse_archive_ledger(_read_text(root / "archive.md"))
    patterns = watch_patterns.parse_patterns_for_panel(_read_text(root / watch_patterns.PATTERNS_FILE), today)
    counts = {
        "guess": sum(1 for row in active if row["kind"] == questions.GUESS),
        "try": sum(1 for row in active if row["kind"] == questions.TRY),
        "check": sum(1 for row in active if row["kind"] == questions.CHECK),
        "say": sum(1 for row in active if row["kind"] == questions.SAID),
        "change": sum(1 for row in active if row["kind"] == questions.CHANGE),
        "join": sum(1 for row in active if row["kind"] == questions.JOIN),
        "waiting": len(waiting),
        "unseen": len(unseen),
        "total_active": len(active),
        "settled": _as_int(archive["total"]),
        "patterns": _as_int(patterns["total"]),
    }
    return {
        "metrics": _parse_metrics(own_lines),
        "active": active,
        "waiting": waiting,
        "unseen": unseen,
        "changes": changes,
        "patterns": patterns,
        "archive": archive,
        "counts": counts,
    }


def read_ledger_page(
    root: Path,
    today: date,
    *,
    patterns_offset: int = 0,
    patterns_limit: int = 50,
    max_bytes: int = RPC_SOFT_BUDGET,
) -> dict[str, object]:
    """账本 RPC 专用读取：规律仅返回摘要列表并支持分页，整包严格控制在字节预算内。"""
    own_lines, active = _parse_active_and_own(root, today)
    waiting = _parse_waiting_rows(root, today)
    unseen = _parse_unseen(_read_text(root / "unseen.md"))
    changes = _parse_changes(_read_text(root / questions.CHANGES))
    archive = _parse_archive_ledger(_read_text(root / "archive.md"))
    patterns = watch_patterns.parse_patterns_summary_for_panel(
        _read_text(root / watch_patterns.PATTERNS_FILE),
        today,
        offset=patterns_offset,
        limit=patterns_limit,
        max_bytes=min(32 * 1024, max_bytes // 2),
    )
    metrics = _parse_metrics(own_lines)
    counts = {
        "guess": sum(1 for row in active if row["kind"] == questions.GUESS),
        "try": sum(1 for row in active if row["kind"] == questions.TRY),
        "check": sum(1 for row in active if row["kind"] == questions.CHECK),
        "say": sum(1 for row in active if row["kind"] == questions.SAID),
        "change": sum(1 for row in active if row["kind"] == questions.CHANGE),
        "join": sum(1 for row in active if row["kind"] == questions.JOIN),
        "waiting": len(waiting),
        "unseen": len(unseen),
        "total_active": len(active),
        "settled": _as_int(archive["total"]),
        "patterns": _as_int(patterns["total"]),
    }
    resp: dict[str, object] = {
        "metrics": metrics,
        "active": active,
        "waiting": waiting,
        "unseen": unseen,
        "changes": changes,
        "patterns": patterns,
        "archive": archive,
        "counts": counts,
        "truncated": False,
    }
    if json_bytes(resp) <= max_bytes:
        return resp

    # 防御性预算收紧：保留完整 counts，优先裁剪历史列表项，绝不突破 128 KiB 预算。
    resp["truncated"] = True
    archive_items = archive.get("items")
    if isinstance(archive_items, list):
        while archive_items and json_bytes(resp) > max_bytes:
            archive_items.pop()
    while changes and json_bytes(resp) > max_bytes:
        changes.pop()
    while unseen and json_bytes(resp) > max_bytes:
        unseen.pop()
    while waiting and json_bytes(resp) > max_bytes:
        waiting.pop()
    while active and json_bytes(resp) > max_bytes:
        active.pop()
    p_items = patterns.get("items")
    if isinstance(p_items, list):
        while len(p_items) > 1 and json_bytes(resp) > max_bytes:
            p_items.pop()
        p_off = _as_int(patterns.get("offset"))
        p_total = _as_int(patterns.get("total"))
        patterns["next_offset"] = p_off + len(p_items) if p_off + len(p_items) < p_total else None
    snaps = metrics.get("snapshots")
    if isinstance(snaps, list):
        while snaps and json_bytes(resp) > max_bytes:
            snaps.pop()
    defs = metrics.get("defs")
    if isinstance(defs, list):
        while defs and json_bytes(resp) > max_bytes:
            defs.pop()
    return resp


def _decode_utf8_prefix(raw: bytes) -> tuple[str, int]:
    """解码字节块的最大合法 UTF-8 前缀，返回 (text, consumed_bytes)。"""
    if not raw:
        return "", 0
    end = len(raw)
    # UTF-8 单字符最多 4 字节，最多回退 3 字节即可去掉尾部截断字符
    for trim in range(min(4, end)):
        try:
            text = raw[: end - trim].decode("utf-8")
            return text, end - trim
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), len(raw)


def read_panel_file(
    root: Path,
    name: str,
    *,
    offset: int = 0,
    revision: str | None = None,
    chunk_bytes: int = 64 * 1024,
    max_bytes: int = RPC_SOFT_BUDGET,
) -> dict[str, object]:
    """按 UTF-8 字节安全分片读取白名单面板文件，不受 20k 字符截断且带 revision 一致性校验。"""
    if name not in ALLOWED_PANEL_FILES:
        raise PluginUiRpcInvalidRequest("文件名无效或不在允许列表中")
    root_resolved = root.resolve()
    target = (root / name).resolve()
    if target.parent != root_resolved:
        raise PluginUiRpcInvalidRequest("文件路径越界")
    if not target.is_file():
        return {
            "name": name,
            "text": "",
            "revision": "missing:0",
            "offset": 0,
            "next_offset": None,
            "total_bytes": 0,
            "stale": False,
        }

    stat = target.stat()
    current_rev = f"{stat.st_mtime_ns}:{stat.st_size}"
    total_bytes = stat.st_size
    if revision is not None and offset > 0 and revision != current_rev:
        return {
            "name": name,
            "text": "",
            "revision": current_rev,
            "offset": offset,
            "next_offset": 0,
            "total_bytes": total_bytes,
            "stale": True,
        }

    off = max(0, min(offset, total_bytes))
    if off >= total_bytes:
        return {
            "name": name,
            "text": "",
            "revision": current_rev,
            "offset": off,
            "next_offset": None,
            "total_bytes": total_bytes,
            "stale": False,
        }

    step = max(64, min(chunk_bytes, total_bytes - off))
    with target.open("rb") as handle:
        handle.seek(off)
        raw_window = handle.read(step)

    while True:
        chunk = raw_window[:step]
        # 未到文件尾时优先在换行处切分，减少跨片断行
        if off + step < total_bytes:
            nl = chunk.rfind(b"\n")
            if nl >= max(1, len(chunk) // 2):
                chunk = chunk[: nl + 1]
        text, consumed = _decode_utf8_prefix(chunk)
        if consumed == 0 and raw_window:
            # 极端异常偏移：至少前进 1 个字符避免死循环
            text = raw_window[:4].decode("utf-8", errors="replace")[:1]
            consumed = max(1, len(text.encode("utf-8")))
        next_off = off + consumed if off + consumed < total_bytes else None
        resp: dict[str, object] = {
            "name": name,
            "text": text,
            "revision": current_rev,
            "offset": off,
            "next_offset": next_off,
            "total_bytes": total_bytes,
            "stale": False,
        }
        if json_bytes(resp) <= max_bytes or step <= 64:
            return resp
        step = max(64, step // 2)


def project_loops_for_panel(loops_list: Iterable[Mapping[str, object]]) -> list[dict[str, object]]:
    """仅保留面板按钮与 study 摘要真正用到的 Loop 字段。"""
    out: list[dict[str, object]] = []
    for item in loops_list:
        raw_last = item.get("last_run")
        last_run: dict[str, object] | None = None
        if isinstance(raw_last, Mapping):
            last_run = {
                "at": raw_last.get("at"),
                "status": raw_last.get("status"),
                "duration_s": raw_last.get("duration_s"),
                "changed": raw_last.get("changed") if isinstance(raw_last.get("changed"), list) else [],
            }
        out.append({
            "name": item.get("name"),
            "label": item.get("label"),
            "enabled": bool(item.get("enabled")),
            "schedule": item.get("schedule"),
            "last_run": last_run,
        })
    return out


def _compute_day_summary(
    ticks: Sequence[Mapping[str, object]],
    talk: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    verdicts_total = 0
    quiet_total = 0
    rounds_total = 0
    did_total = 0
    running = False
    recent_items: list[dict[str, str]] = []
    status_label = {"进行中": "进行中…", "complete": "做完了", "timeout": "超时", "failed": "失败", "error": "出错", "cancelled": "被取消"}

    for tick in ticks:
        at = str(tick.get("at") or "")
        raw_verdicts = tick.get("verdicts")
        if isinstance(raw_verdicts, list):
            for item in raw_verdicts:
                if not isinstance(item, Mapping):
                    continue
                if item.get("to") == "log_summary":
                    cnt = _as_int(item.get("count"))
                    verdicts_total += cnt
                    quiet_total += cnt
                else:
                    verdicts_total += 1
                    if item.get("to") == "log":
                        quiet_total += 1
        raw_rounds = tick.get("rounds")
        if isinstance(raw_rounds, list):
            for r in raw_rounds:
                if not isinstance(r, Mapping):
                    continue
                rounds_total += 1
                st = str(r.get("status") or "")
                if st == "进行中":
                    running = True
                left = r.get("left")
                if isinstance(left, list):
                    did_total += sum(1 for it in left if isinstance(it, Mapping) and it.get("kind") != "said")
                label = str(r.get("label") or "")
                q_note = str(r.get("question_note") or "")
                said_txt = str(r.get("said") or "")
                desc = q_note or said_txt or status_label.get(st, st)
                recent_items.append({"at": at, "text": clip(f"{label}：{desc}", 160)})

    said_total = 0
    for row in talk:
        if row.get("kind") == "push":
            said_total += 1
            recent_items.append({"at": str(row.get("at") or ""), "text": clip(f"说了一句：{row.get('text') or ''}", 160)})

    recent_items.sort(key=lambda it: it["at"], reverse=True)
    last_tick = str(ticks[-1].get("at") or "") if ticks else ""
    return {
        "verdicts": verdicts_total,
        "quiet": quiet_total,
        "rounds": rounds_total,
        "said": said_total,
        "did": did_total,
        "last_tick": last_tick,
        "running": running,
        "recent": recent_items[:4],
    }


def _shrink_tick_copy(tick: Mapping[str, object], text_cap: int = 300) -> dict[str, object]:
    copied = dict(tick)
    raw_rounds = tick.get("rounds")
    if isinstance(raw_rounds, list):
        new_rounds: list[dict[str, object]] = []
        for r in raw_rounds:
            if not isinstance(r, Mapping):
                continue
            rc = dict(r)
            if isinstance(rc.get("said"), str):
                rc["said"] = clip(str(rc["said"]), text_cap)
            left = rc.get("left")
            if isinstance(left, list):
                rc["left"] = [
                    {**it, "text": clip(str(it.get("text") or ""), min(160, text_cap))}
                    if isinstance(it, Mapping) and isinstance(it.get("text"), str)
                    else dict(it)
                    for it in left
                    if isinstance(it, Mapping)
                ][:20]
            new_rounds.append(rc)
        copied["rounds"] = new_rounds
    raw_verdicts = tick.get("verdicts")
    if isinstance(raw_verdicts, list):
        copied["verdicts"] = [
            {**it, "title": clip(str(it.get("title") or ""), 120), "why": clip(str(it.get("why") or ""), 120)}
            if isinstance(it, Mapping) and it.get("to") != "log_summary"
            else dict(it)
            for it in raw_verdicts
            if isinstance(it, Mapping)
        ]
    return copied


def build_day_page(
    *,
    day: date,
    today: date,
    now_hhmm: str,
    interval: int,
    ticks: list[dict[str, object]],
    lanes: list[dict[str, object]],
    talk: list[dict[str, str]],
    usage: dict[str, object],
    counts: dict[str, int],
    inbox_count: int,
    upcoming: list[dict[str, str]],
    loops: list[dict[str, object]],
    loop_state: Mapping[str, object],
    watch_enabled: bool,
    offset: int = 0,
    max_bytes: int = RPC_SOFT_BUDGET,
) -> dict[str, object]:
    """组装 day RPC 响应：正常天一次返回完，极端大天按最新优先自动分页，确保永不超限。"""
    summary = _compute_day_summary(ticks, talk)
    base: dict[str, object] = {
        "date": day.isoformat(),
        "today": today.isoformat(),
        "now": now_hhmm,
        "interval": interval,
        "usage": usage,
        "ledger": {"counts": counts},
        "inbox_count": inbox_count,
        "upcoming": upcoming,
        "summary": summary,
        "loops": loops,
        "busy": loop_state.get("busy", False),
        "running_kind": loop_state.get("running_kind"),
        "running_since": loop_state.get("running_since"),
        "running_run_id": loop_state.get("running_run_id"),
        "running_session_id": loop_state.get("running_session_id"),
        "watch_enabled": watch_enabled,
    }
    if offset == 0:
        full_resp = {
            **base,
            "ticks": ticks,
            "lanes": lanes,
            "talk": talk,
            "offset": 0,
            "next_offset": None,
        }
        if json_bytes(full_resp) <= max_bytes:
            return full_resp

    # 超出软预算或请求续页：按最新优先对 ticks 分页（offset=0 附带受预算保护的 lanes 与 talk）。
    rev_ticks = list(reversed(ticks))
    total_ticks = len(rev_ticks)
    off = max(0, min(offset, total_ticks))

    page_lanes: list[dict[str, object]] = [
        {"source": lane["source"], "segments": list(cast(list[dict[str, str]], lane["segments"]))}
        for lane in lanes
    ] if off == 0 else []
    page_talk: list[dict[str, str]] = list(talk) if off == 0 else []
    page_ticks_rev: list[dict[str, object]] = []

    resp: dict[str, object] = {
        **base,
        "ticks": page_ticks_rev,
        "lanes": page_lanes,
        "talk": page_talk,
        "offset": off,
        "next_offset": None,
    }
    # 如果仅基础字段 + lanes/talk 就已过半预算，先给 ticks 腾出至少一半空间（保留最新 talk 与每源最新 segments）
    non_tick_cap = max(max_bytes // 2, max_bytes - 48 * 1024)
    if off == 0 and json_bytes(resp) > non_tick_cap:
        while len(page_talk) > 10 and json_bytes(resp) > non_tick_cap:
            page_talk.pop(0)
        for lane in page_lanes:
            segs = cast(list[dict[str, str]], lane["segments"])
            while len(segs) > 4 and json_bytes(resp) > non_tick_cap:
                # 保留零点继承与最新段，淘汰中间较早段
                del segs[1]
        while page_talk and json_bytes(resp) > non_tick_cap:
            page_talk.pop(0)

    for raw_tick in rev_ticks[off:]:
        page_ticks_rev.append(raw_tick)
        resp["next_offset"] = off + len(page_ticks_rev) if off + len(page_ticks_rev) < total_ticks else None
        if json_bytes(resp) > max_bytes:
            if len(page_ticks_rev) > 1:
                page_ticks_rev.pop()
                resp["next_offset"] = off + len(page_ticks_rev) if off + len(page_ticks_rev) < total_ticks else None
                break
            # 单条 tick 超过剩余预算：逐步裁剪预览文本，确保游标推进且不超 max_bytes
            shrunk = _shrink_tick_copy(raw_tick, text_cap=300)
            page_ticks_rev[-1] = shrunk
            if json_bytes(resp) > max_bytes:
                shrunk = _shrink_tick_copy(raw_tick, text_cap=80)
                page_ticks_rev[-1] = shrunk
            for list_key in ("notes", "failures", "memory", "verdicts", "rounds"):
                arr = shrunk.get(list_key)
                if isinstance(arr, list):
                    while len(arr) > 1 and json_bytes(resp) > max_bytes:
                        arr.pop()
            resp["next_offset"] = off + len(page_ticks_rev) if off + len(page_ticks_rev) < total_ticks else None
            break

    resp["ticks"] = list(reversed(page_ticks_rev))
    return resp


def _match_said_outcome(text: str, candidates: list[tuple[str, str]]) -> str:
    norm = " ".join(text.split()).replace("」", "")
    if not norm:
        return ""
    best_len = 0
    best_outcome = ""
    for head, outcome in candidates:
        if not head:
            continue
        if norm.startswith(head[:20]) or head.startswith(norm[:20]):
            overlap = 0
            for a, b in zip(norm, head, strict=False):
                if a != b:
                    break
                overlap += 1
            if overlap > best_len:
                best_len = overlap
                best_outcome = outcome
    return best_outcome


def annotate_said_outcomes(
    root: Path,
    day: date,
    talk: list[dict[str, str]],
    ticks: Iterable[Mapping[str, object]],
) -> None:
    mm_dd = f"{day:%m-%d}"
    candidates: list[tuple[str, str]] = []
    for raw in _read_text(root / "archive.md").splitlines():
        if (m_done := _DONE_LEDGER.match(raw.strip())) and m_done.group(2) == questions.SAID:
            if m_said := _SAID_ENTRY.match(m_done.group(3).strip()):
                if m_said.group(2) == mm_dd:
                    candidates.append((m_said.group(4), m_done.group(4)))
    for row in questions.parse(_read_text(root / questions.WAITING)):
        if row.kind == questions.SAID and (m_said := _SAID_ENTRY.match(row.text)):
            if m_said.group(2) == mm_dd:
                candidates.append((m_said.group(4), "等回音"))
    if not candidates:
        return
    for row in talk:
        if row.get("kind") == "push":
            if outcome := _match_said_outcome(str(row.get("text") or ""), candidates):
                row["outcome"] = outcome
    for tick in ticks:
        raw_rounds = tick.get("rounds")
        if not isinstance(raw_rounds, list):
            continue
        for round_item in raw_rounds:
            if not isinstance(round_item, Mapping):
                continue
            left = round_item.get("left")
            if not isinstance(left, list):
                continue
            for entry in left:
                if isinstance(entry, dict) and entry.get("kind") == "said":
                    if outcome := _match_said_outcome(str(entry.get("text") or ""), candidates):
                        entry["outcome"] = outcome

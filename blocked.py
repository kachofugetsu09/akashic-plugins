"""blocked 审批与交互选择题屏幕解析与按键应答编译（参考 Alma fq/Hei 逻辑）。"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any, Literal

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_WORKING_RE = re.compile(
    r"(?:esc\s+to\s+interrupt|ctrl\+c\s+to\s+(?:interrupt|cancel)"
    r"|(?:^|\s)[•●⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]\s*(?:Working|Thinking|Running|Searching|Reading|Editing|Executing|Planning)\b"
    r"|\b(?:Working|Thinking|Running)\s*\(\s*\d+(?:m\s*\d+)?s\b)",
    re.IGNORECASE | re.MULTILINE,
)
_GENERIC_IDLE_RE = re.compile(r"(?m)^\s*(?:[>❯›]\s*$|>\s*Try\s+\")")
_OPT_RE = re.compile(r"^\s*(?:([❯›>▸])\s*)?(\d+)[.)]\s+(.+?)\s*$")
_CURSOR_OPT_RE = re.compile(r"^(\s*)([❯›>▸])\s+(.+?)\s*$")
_CHECK_RE = re.compile(r"^\[([ xX✓✔☒])\]\s*(.*)$")
_SUBMIT_RE = re.compile(r"^\s*([❯›>▸])?\s*(Submit|Next)(?:\s{3,}.*)?$")
_BOX_ONLY_RE = re.compile(r"^[\s─━═╭╮╰╯│┃┌┐└┘├┤┬┴┼]+$")
_HINT_RE = re.compile(r"(?:\benter\b|\besc\b|confirm|select|cancel|↑|↓|space)", re.IGNORECASE)
_NAV_HINT_RE = re.compile(r"(?:↑\s*/\s*↓|navigate|↑.*↓|↓.*↑)", re.IGNORECASE)
_QUESTION_CUE_RE = re.compile(r"(?:\?|？|\b(?:trust|allow|approve|confirm|review|update|permission|hooks|choose|select)\b|确认|允许|信任|选择)", re.IGNORECASE)
_YN_RE = re.compile(r"\((?:y/n|Y/n|y/N)\)|\[(?:y/N|Y/n)\]|Approve\?|Allow\?", re.IGNORECASE)
_DANGEROUS_CMD_RE = re.compile(
    r"(?:\brm\s+-[a-z]*r[a-z]*f|\brm\s+-rf\b|\bgit\s+reset\s+--hard\b|\bgit\s+push\s+(?:--force|-f)\b"
    r"|\bsudo\s+|\bdd\s+if=|\bdd\s+of=/dev/|\bmkfs\.|\bchmod\s+-R\s+777\b|>\s*/dev/sd|\bcurl\b[^|\n]*\|\s*(?:ba)?sh\b)",
    re.IGNORECASE,
)
_ALWAYS_ALLOW_RE = re.compile(r"(?:\balways\b|don'?t\s+ask|for\s+this\s+session|始终允许|不再询问|永久允许)", re.IGNORECASE)
_CUSTOM_INPUT_RE = re.compile(
    r"^(?:(?:no,\s*)?type\s+something\b|write-in[.…]*$|输入自定义|其他[（(]请(?:输入|说明))", re.IGNORECASE,
)
_AGY_QUESTION = re.compile(r"^Question \d+/\d+\s*:")
_AGY_NUMBER = re.compile(r"^[>❯›]?\s*\d+[.)](?:\s|$)")
_STARTUP_WAITING_RE = re.compile(r"^\s*Waiting\s+for\s+startup(?:\s*[·•]\s*esc\s+cancel)?\s*$", re.IGNORECASE)
_IDLE_COMPOSER_RE = re.compile(
    r"^\s*(?:[›>❯]\s*Ask\s+\w+\s+to\s+do\s+anything|\?\s+for\s+shortcuts)\s*$", re.IGNORECASE
)
_STRONG_DIALOG_RE = re.compile(
    r"(?:"
    r"folder\s+access.{0,300}trust\s+this\s+folder\?.{0,400}(?:trust\s+and\s+continue|enter\s+continue)"
    r"|do\s+you\s+trust\s+the\s+contents\s+of\s+this\s+(?:directory|project)\?"
    r"|yes,\s*i\s+trust\s+this\s+folder"
    r"|update\s+available.{0,300}(?:update\s+now|skip\s+until\s+next\s+version|enter\s+continue\s*[·•]\s*esc\s+skip)"
    r")",
    re.IGNORECASE,
)


def _annotate_prompt_safety(prompt: dict[str, Any]) -> dict[str, Any]:
    """检测高危命令并锁定“始终允许”选项，同时标注多选/自定义输入特征。"""
    haystack = f"{prompt.get('question') or ''}\n{prompt.get('context') or ''}"
    m = _DANGEROUS_CMD_RE.search(haystack)
    dangerous = m is not None
    prompt["dangerous"] = dangerous
    prompt["danger_reason"] = f"命中高危模式 `{m.group(0).strip()}`，已禁止升级为始终允许" if m else ""
    opts = list(prompt.get("options") or [])
    has_checks = any(o.get("checked") is not None for o in opts)
    prompt["multi_select"] = has_checks
    for o in opts:
        lbl = str(o.get("label") or "")
        o["is_always"] = bool(_ALWAYS_ALLOW_RE.search(lbl))
        o["blocked_by_danger"] = bool(dangerous and o["is_always"])
        o["allows_text"] = bool(_CUSTOM_INPUT_RE.search(lbl))
    prompt["options"] = opts
    prompt["fingerprint"] = prompt_fingerprint(prompt["question"], opts, context=prompt["context"], submit=prompt.get("submit"))
    return prompt


def prompt_fingerprint(question: str, options: list[dict[str, Any]], *, context: str = "", submit: str | None = None) -> str:
    """命令、选项和已选内容属于题目本身。光标可移动，答复时按现场位置计算。"""
    rows = [(o["number"], o["label"], o.get("checked")) for o in options]
    raw = json.dumps([context, question, rows, submit], ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def _pick_question(before: list[str]) -> tuple[str, str]:
    ctx_lines = [ln.strip() for ln in before[-10:] if ln.strip() and not _BOX_ONLY_RE.match(ln)]
    if not ctx_lines:
        return "等待确认", ""
    if _AGY_QUESTION.match(ctx_lines[-1]):
        return ctx_lines[-1], "\n".join(ctx_lines[:-1])
    q_line = next((ln for ln in reversed(ctx_lines) if "?" in ln or "？" in ln), "")
    if q_line:
        rest = [ln for ln in ctx_lines if ln != q_line]
        return q_line, "\n".join(rest)
    if len(ctx_lines) == 1:
        return ctx_lines[0], ""
    return ctx_lines[0], "\n".join(ctx_lines[1:])


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")


_IDLE_PLACEHOLDER_HINTS = (
    "ask codex",
    "explain ",
    "find and fix",
    "summarize ",
    "improve ",
    "write tests",
    "implement ",
    "refactor ",
    "review ",
    "debug ",
)


def _is_idle_prompt_ready(screen_text: str) -> bool:
    if "esc back" in screen_text or "esc to interrupt" in screen_text.lower():
        return False
    for line in reversed(screen_text.splitlines()):
        m = re.match(r"^\s*[›»](?:\s+(.*))?$", line)
        if not m:
            continue
        rest = (m.group(1) or "").strip()
        if not rest:
            return True
        low = rest.lower()
        if any(low.startswith(h) for h in _IDLE_PLACEHOLDER_HINTS):
            return True
        return False
    return False


_CODEX_FOOTER_HINT_RE = re.compile(
    r"(?:←\s*for\s+agents|\?\s*for\s+shortcuts|context\s+left|f2\s+to\s+view|shift\+tab|tab to queue|·)",
    re.IGNORECASE,
)


def _is_codex_composer_footer(trailing_lines: list[str]) -> bool:
    """Codex 0.177+ 在空输入行下方会渲染空行与底部模型/路径/快捷键状态栏。"""
    saw_blank = False
    footer_lines: list[str] = []
    for raw in trailing_lines:
        text = strip_ansi(raw).strip()
        if not text:
            if not footer_lines:
                saw_blank = True
            continue
        if _BOX_ONLY_RE.fullmatch(text):
            return True
        if not saw_blank and not _CODEX_FOOTER_HINT_RE.search(text):
            # 紧贴输入行下一行的非状态栏文本属于多行草稿，例如 "› \nsecond line"。
            return False
        if _OPT_RE.match(text) or text[0] in "›»❯>":
            return False
        footer_lines.append(text)
    if not footer_lines:
        return True
    return len(footer_lines) <= 4 and any(_CODEX_FOOTER_HINT_RE.search(ln) for ln in footer_lines)


def has_empty_composer(agent: str, screen: str) -> bool:
    """只看输入区。Codex 的灰色占位符与同文草稿要靠终端样式区分。"""
    markers = {"codex": "›»", "agy": ">", "claude": "❯"}.get(agent)
    if not markers:
        return True
    if agent == "agy" and "ctrl+k approve" in strip_ansi(screen) and parse_blocked_screen(screen):
        return False
    lines = screen.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        line = strip_ansi(lines[index]).strip()
        if not line or line[0] not in markers:
            continue
        marker = line[0]
        trailing = lines[index + 1:]
        # 光标也会出现在选择菜单和历史气泡里。真实输入区下方只有空白、分隔线或 Codex 状态栏。
        if agent == "codex":
            if not _is_codex_composer_footer(trailing):
                return False
        else:
            for raw in trailing:
                text = strip_ansi(raw).strip()
                if text:
                    if not _BOX_ONLY_RE.fullmatch(text):
                        return False
                    break
        value = line[len(marker):].strip()
        if not value:
            return True
        styled_value = lines[index].split(marker, 1)[1]
        if agent == "codex":
            return "\x1b[2m" in styled_value and _is_idle_prompt_ready(line)
        if agent == "agy":
            return value.startswith(('Try "', 'Plan mode: research & plan only')) and "\x1b[38;5;8m" in styled_value
        return (value.startswith('Try "') or value == "Press up to edit queued messages") and "\x1b[2m" in styled_value
    return False


_AGY_SPINNER = re.compile(
    r"^[⣾⣽⣻⢿⡿⣟⣯⣷]\s*(?:\d+\s*/\s*\d+\s+steps?\b"
    r"|(?:Working|Thinking|Running|Searching|Reading|Editing|Executing|Planning)\b|\S.*(?:…|\.\.\.)$)",
    re.IGNORECASE,
)
_AGY_QUEUE = re.compile(r"^▸\s+.*\(alt\+m\s+to\s+send\s+immediately\)$", re.IGNORECASE)
_AGY_STEP_ROW = re.compile(r"^\s+(?:⎿|[✓✔●○◦•]\s|\.\.\.|…)")


def is_agy_working_screen(visible_text: str) -> bool:
    """只认紧贴最后一个输入框的进度区。正文或中断提示隔开后，旧步骤不再有效。"""
    lines = [line.rstrip() for line in strip_ansi(visible_text).rstrip().splitlines()[-24:] if line.strip()]
    for i in range(len(lines) - 1, -1, -1):
        if not re.match(r"^>(?:\s|$)", lines[i].strip()):
            continue
        # 裁剪的屏幕可能只剩历史提问和进度行，没有底部输入框。
        if i == len(lines) - 1 or _INPUT_EDGE.fullmatch(lines[i + 1].strip()):
            lines = lines[:i]
            if lines and _INPUT_EDGE.fullmatch(lines[-1].strip()):
                lines.pop()
        break
    if lines and (_AGY_QUEUE.fullmatch(lines[-1].strip()) or _AGY_QUEUE.fullmatch(" ".join(lines[-2:]).strip())):
        return True
    for line in reversed(lines):
        if _AGY_SPINNER.match(line.strip()):
            return True
        if not _AGY_STEP_ROW.match(line):
            break
    return False


def classify_visible_screen(visible_text: str) -> Literal["working", "idle", "unknown"]:
    """当未解析出明确审批菜单时，识别屏幕是否实际处于运行中（Working / esc to interrupt）或空闲提示符。"""
    clean = strip_ansi(visible_text)
    if not clean.strip():
        return "unknown"
    tail = "\n".join(clean.rstrip().splitlines()[-24:])
    if _WORKING_RE.search(tail) or is_agy_working_screen(tail):
        return "working"
    if _is_idle_prompt_ready(tail) or _GENERIC_IDLE_RE.search(tail):
        return "idle"
    return "unknown"


def raw_fallback_prompt(visible_text: str) -> dict[str, Any]:
    """为确实无法归类但需要用户手动处理的未知终端阻塞屏构造带指纹的兜底确认卡。"""
    clean_lines = [ln for ln in strip_ansi(visible_text).strip().splitlines() if ln.strip()][-12:]
    ctx_text = "\n".join(clean_lines)
    raw_opts = [
        {"number": 1, "label": "确认 (Enter)", "selected": True, "checked": None},
        {"number": 2, "label": "取消 (Esc)", "selected": False, "checked": None},
    ]
    return {
        "kind": "raw",
        "question": "远端 Agent 正在等待交互确认",
        "context": ctx_text,
        "options": raw_opts,
        "hints": "",
        "cursor": 0,
        "fingerprint": prompt_fingerprint(ctx_text, raw_opts),
        "dangerous": False,
        "danger_reason": "",
    }


_INPUT_EDGE = re.compile(r"^(?:[─━═]{3,}|╭[─━]+╮|╰[─━]+╯)$")
_INPUT_ROW = re.compile(r"^[>❯›»](?:\s|$)")
_NOTE_START = re.compile(r"<hc(?:\s[^>]*)?>")


def _dialog_lines(visible_text: str) -> tuple[list[str], list[str]]:
    """分出最后一个输入框上方的内容与框下方的菜单，排除转述的终端内容。"""
    lines: list[str] = []
    in_note = False
    for line in strip_ansi(visible_text).splitlines():
        # 1. Herdr 给主窗格的通知可能完整引用另一个窗格的菜单。
        if _INPUT_EDGE.fullmatch(line.strip()):
            in_note = False
        if in_note or _NOTE_START.search(line):
            in_note = "</hc>" not in line
            lines.append("")
        else:
            lines.append(line.rstrip())

    # 2. 编号选项也有光标。只有分隔线之间的普通输入行才是输入框。
    tail = lines[-40:]
    edge = -1
    start = 0
    before_input: list[str] = []
    for i, line in enumerate(tail):
        if not _INPUT_EDGE.fullmatch(line.strip()):
            continue
        if edge >= 0 and i - edge <= 10:
            row = next((s.strip(" │┃║") for s in tail[edge + 1:i] if s.strip(" │┃║")), "")
            if _INPUT_ROW.match(row) and not _OPT_RE.match(row):
                start = i + 1
                before_input = tail[:edge]
        edge = i
    return before_input, tail[start:]


def _agy_approval(before_input: list[str]) -> dict[str, Any] | None:
    """Agy 子任务的审批面板紧贴输入框上边缘，按快捷键处理，没有选中项。"""
    lines = [s.strip() for s in before_input if s.strip() and not _BOX_ONLY_RE.fullmatch(s)]
    if not lines or not re.fullmatch(r"┃\s*ctrl\+k approve\s*·\s*alt\+j manage", lines[-1]):
        return None
    start = len(lines) - 1
    while start and lines[start - 1].startswith("┃"):
        start -= 1
    body = [s[1:].strip() for s in lines[start:-1]]
    if len(body) < 2 or " needs approval for " not in body[0] or not body[1].startswith(("● ", "• ")):
        return None
    return _annotate_prompt_safety({
        "kind": "agy_approval", "question": body[0], "context": "\n".join(body[1:]),
        "cursor": -1, "hints": lines[-1][1:].strip(),
        "options": [
            {"number": 1, "label": "仅允许这一次", "selected": False, "checked": None},
            {"number": 2, "label": "打开审批管理（可拒绝）", "selected": False, "checked": None},
        ],
    })


def _join_question_lines(lines: list[str]) -> list[str]:
    """Agy 窄屏问题会折回首列，有时序号和选项占两行。其他菜单保持原样。"""
    result: list[str] = []
    wrapping = False
    in_question = False
    for line in lines:
        text = line.strip()
        if _AGY_QUESTION.match(text):
            in_question = True
            wrapping = True
        elif in_question and _AGY_NUMBER.match(text):
            wrapping = True
        elif not text or _BOX_ONLY_RE.fullmatch(text) or _NAV_HINT_RE.search(text) or text.lower().startswith("esc "):
            wrapping = False
            if text:
                in_question = False
        elif wrapping and line == text:
            # 全角字之间直接拼接；英文单词之间补回折行处的空格。
            both_wide = all(unicodedata.east_asian_width(c) in "WF" for c in (result[-1][-1], text[0]))
            result[-1] += ("" if both_wide else " ") + text
            continue
        else:
            wrapping = False
        result.append(line)
    return result


def parse_blocked_screen(visible_text: str) -> dict[str, Any] | None:
    """从 Herdr pane.read(source='visible') 识别等待用户确认的编号选项或 Y/N 审批。"""
    before_input, menu = _dialog_lines(visible_text)
    tail = _join_question_lines(menu)

    best: dict[str, Any] | None = None
    opts: list[dict[str, Any]] = []
    start_idx = 0

    for idx, line in enumerate(tail):
        if best and (closing := _SUBMIT_RE.match(line)) and any(o["checked"] is not None for o in opts):
            # Claude 的 Submit/Next 是独立的光标行，后面的聊天入口不参与勾选。
            best.update(submit=closing[2], on_submit=bool(closing[1]), end=idx)
            break
        m = _OPT_RE.match(line)
        if not m:
            continue
        cursor_mark, num_str, label = m.group(1), m.group(2), m.group(3).strip()
        if num_str == "1":
            opts = []
            start_idx = idx
        elif num_str != str(len(opts) + 1):
            opts = []
            continue
        checked: bool | None = None
        cm = _CHECK_RE.match(label)
        if cm:
            checked = cm.group(1) != " "
            label = cm.group(2).strip()
        opts.append({
            "number": int(num_str),
            "label": label,
            "selected": cursor_mark is not None,
            "checked": checked,
        })
        if len(opts) >= 2:
            best = {"start": start_idx, "end": idx, "options": list(opts)}

    if best:
        before = tail[: best["start"]]
        question, context = _pick_question(before)
        hints = next((ln.strip() for ln in tail[best["end"] + 1 :] if _HINT_RE.search(ln)), "")
        has_cursor = any(o["selected"] for o in best["options"])
        # 防止把普通对话里的编号清单误判为交互审批卡：至少具备光标、按键提示或明确询问语境。
        if has_cursor or hints or best.get("submit") or _QUESTION_CUE_RE.search(question):
            cursor = next((i for i, o in enumerate(best["options"]) if o["selected"]), None)
            if best.get("on_submit"):
                cursor = len(best["options"])
            return _annotate_prompt_safety({
                "kind": "choices",
                "question": question,
                "context": context,
                "options": best["options"],
                "submit": best.get("submit"),
                "hints": hints,
                "cursor": cursor,
            })

    # 识别无编号的光标选择菜单（必须具备明确的 ↑/↓ 导航提示，避免误判普通对话输入框）
    hint_idx = next((i for i in range(len(tail) - 1, -1, -1) if _NAV_HINT_RE.search(tail[i])), -1)
    if hint_idx >= 2:
        for idx in range(hint_idx - 1, -1, -1):
            cm = _CURSOR_OPT_RE.match(tail[idx])
            if not cm:
                continue
            indent = len(cm.group(1)) + 2
            label_sel = cm.group(3).strip()
            if not label_sel or len(label_sel) > 100:
                continue
            block: list[tuple[int, str, bool]] = [(idx, label_sel, True)]
            up = idx - 1
            while up >= 0 and tail[up].strip() and not _BOX_ONLY_RE.match(tail[up]):
                lead = len(tail[up]) - len(tail[up].lstrip(" "))
                if abs(lead - indent) <= 2 and len(tail[up].strip()) <= 80 and not tail[up].strip().endswith(("?", "？", ".")):
                    block.insert(0, (up, tail[up].strip(), False))
                    up -= 1
                else:
                    break
            dn = idx + 1
            while dn < hint_idx and tail[dn].strip() and not _BOX_ONLY_RE.match(tail[dn]):
                lead = len(tail[dn]) - len(tail[dn].lstrip(" "))
                if abs(lead - indent) <= 2 and len(tail[dn].strip()) <= 80:
                    block.append((dn, tail[dn].strip(), False))
                    dn += 1
                else:
                    break
            if len(block) >= 2:
                before = tail[: block[0][0]]
                question, context = _pick_question(before)
                # Agy 的配额菜单把每个操作和它的解释画成同缩进的两行。
                title = next((line.strip() for line in reversed(before) if line.strip()), "")
                if title.startswith("Quota limit reached") and tail[hint_idx].strip().startswith("Keyboard:"):
                    details = block[1::2]
                    if len(block) % 2 or any(
                        selected or len(detail.split()) < 4 or len(detail) <= len(action)
                        for (_, action, _), (_, detail, selected) in zip(block[::2], details, strict=True)
                    ):
                        return None
                    question = title
                    context = "\n".join(f"{i}. {row[1]}" for i, row in enumerate(details, 1))
                    block = block[::2]
                parsed_opts = [
                    {"number": i + 1, "label": lbl, "selected": sel, "checked": None}
                    for i, (_, lbl, sel) in enumerate(block)
                ]
                cursor = next((i for i, o in enumerate(parsed_opts) if o["selected"]), 0)
                return _annotate_prompt_safety({
                    "kind": "choices",
                    "question": question,
                    "context": context,
                    "options": parsed_opts,
                    "hints": tail[hint_idx].strip(),
                    "cursor": cursor,
                })

    # 回退：识别非编号的 Y/N 或命令确认
    non_empty = [ln.strip() for ln in tail if ln.strip() and not _BOX_ONLY_RE.match(ln)]
    if non_empty and any(_YN_RE.search(ln) for ln in non_empty[-6:]):
        yn_opts = [
            {"number": 1, "label": "允许 (y)", "selected": True, "checked": None},
            {"number": 2, "label": "拒绝 (n)", "selected": False, "checked": None},
        ]
        return _annotate_prompt_safety({
            "kind": "confirm",
            "question": non_empty[-1],
            "context": "\n".join(non_empty[-6:-1]),
            "options": yn_opts,
            "hints": "Enter 确认 / Esc 取消",
            "cursor": 0,
        })
    return _agy_approval(before_input)


def is_startup_waiting_screen(visible_text: str) -> bool:
    """识别 Codex 等 CLI 刚启动或刚放行信任弹窗后短暂出现的 Waiting for startup 状态栏。"""
    lines = [ln.strip() for ln in strip_ansi(visible_text).splitlines() if ln.strip()]
    if not lines:
        return False
    return any(_STARTUP_WAITING_RE.match(ln) for ln in lines[-5:])


def detect_missed_blocker(visible_text: str, *, allow_generic: bool = False) -> dict[str, Any] | None:
    """补充识别 Herdr 检测规则漏掉的换行信任弹窗或启动阻塞屏，避免监控静默空等。"""
    clean = strip_ansi(visible_text)
    if not clean.strip():
        return None
    prompt = parse_blocked_screen(clean)
    if not prompt:
        return None
    tail = "\n".join(clean.splitlines()[-40:])
    collapsed = " ".join(tail.split())
    if prompt["kind"] == "agy_approval" or _STRONG_DIALOG_RE.search(collapsed):
        return prompt
    if _AGY_QUESTION.match(prompt["question"]) and _NAV_HINT_RE.search(prompt["hints"]):
        return prompt
    if prompt["question"].startswith("Quota limit reached") and prompt["hints"].startswith("Keyboard:"):
        return prompt
    if not allow_generic:
        return None
    non_empty = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    if any(_IDLE_COMPOSER_RE.match(ln) or _STARTUP_WAITING_RE.match(ln) for ln in non_empty[-4:]):
        return None
    has_cursor = any(o.get("selected") for o in (prompt.get("options") or []))
    if prompt.get("kind") == "choices" and has_cursor and prompt.get("hints"):
        return prompt
    return None


def multiselect_keys(
    prompt: dict[str, Any], numbers: list[int], *, write_in: bool = False,
) -> tuple[list[str], str, int]:
    """按目标勾选集合计算差异，返回提交前须核对的屏幕指纹和光标行。"""
    if not prompt.get("multi_select") or (not numbers and not write_in) or len(numbers) != len(set(numbers)):
        raise ValueError("请为多选题提供不重复的最终选项编号")
    options: list[dict[str, Any]] = prompt["options"]
    choices = {o["number"] for o in options if o["checked"] is not None and not o.get("allows_text") and not o.get("blocked_by_danger")}
    if not set(numbers) <= choices:
        raise ValueError("多选仅支持可勾选的普通选项，请核对编号")
    cursor = prompt["cursor"]
    if cursor is None:
        raise ValueError("无法确定多选题光标，请打开终端核对")
    submit = prompt.get("submit")
    hints = prompt["hints"].lower()
    if not submit and not ("space toggle" in hints and ("enter submit" in hints or "enter write-in" in hints)):
        raise ValueError("无法确认勾选与提交按键，请打开终端核对")

    # 1. Agy 用空格切换，Claude 用回车切换。只翻转有差异的复选框。
    keys: list[str] = []
    expected = [o.copy() for o in options]
    for i, opt in enumerate(expected):
        if opt["checked"] is None or opt["checked"] == (opt["number"] in numbers):
            continue
        if opt["number"] not in choices:
            raise ValueError("题目包含已填写的自定义内容或锁定项，请打开终端核对")
        keys.extend(["down" if i > cursor else "up"] * abs(i - cursor))
        keys.append("enter" if submit else "space")
        opt["checked"] = not opt["checked"]
        cursor = i

    # 2. Claude 要移到提交行。Agy 需要避开 Write-in 输入行。
    target = len(options) if submit else cursor
    if write_in:
        rows = [i for i, o in enumerate(options) if o["allows_text"] and o["label"].lower().startswith("write-in")]
        if submit or len(rows) != 1:
            raise ValueError("该多选题不支持同时提交自填文本")
        target = rows[0]
    elif not submit and options[cursor]["checked"] is None:
        target = numbers[0] - 1
    keys.extend(["down" if target > cursor else "up"] * abs(target - cursor))
    fp = prompt_fingerprint(prompt["question"], expected, context=prompt["context"], submit=submit)
    return keys, fp, target


def agy_write_in_ready(screen: str, prompt: dict[str, Any]) -> bool:
    """确认 Agy 已在原问题上打开空的自填框。重绘导致的上文滚动不改变题目。"""
    current = parse_blocked_screen(screen)
    if not current or current["question"] != prompt["question"]:
        return False
    if prompt_fingerprint(current["question"], current["options"]) != prompt_fingerprint(
        prompt["question"], prompt["options"],
    ):
        return False
    cursor = current["cursor"]
    return bool(
        cursor is not None and cursor < len(current["options"]) and current["options"][cursor]["allows_text"]
        and re.search(r"(?mi)^\s*Your answer:\s*enter Submit\s*·\s*esc Back\s*$", strip_ansi(screen))
    )


def build_answer_steps(
    prompt: dict[str, Any],
    *,
    option: int | None = None,
    text: str | None = None,
    cancel: bool = False,
) -> list[dict[str, Any]]:
    """将 GUI 的审批或选择动作编译为按序发送给 Herdr 的 keys/text 步骤。"""
    if prompt["kind"] == "agy_approval":
        if cancel or text is not None or option not in (1, 2):
            raise ValueError("请明确选择单次批准或打开审批管理页，拒绝需在管理页确认")
        return [{"keys": ["ctrl+k" if option == 1 else "alt+j"]}]
    if cancel:
        return [{"keys": ["esc"]}]

    if prompt.get("kind") == "confirm":
        if text is not None:
            raise ValueError("确认题不接收文本")
        if option == 1:
            return [{"text": "y"}, {"keys": ["enter"]}]
        if option == 2:
            return [{"text": "n"}, {"keys": ["enter"]}]
        raise ValueError("确认题必须明确传入 option=1（允许）或 option=2（拒绝）")

    options = list(prompt.get("options") or [])
    if option is None or option < 1 or option > len(options):
        raise ValueError(f"无效选项编号: {option}（可选 1..{len(options)}）")
    choice = options[option - 1]
    if choice.get("blocked_by_danger"):
        raise ValueError("该高风险命令不允许选择始终放行，请核对后单次确认或拒绝")
    if text is not None and not choice.get("allows_text"):
        raise ValueError("当前选项不接收文本，请选择自填项")
    if choice.get("allows_text") and not (text and text.strip()):
        raise ValueError("自填项需要提供非空文本")
    if prompt.get("multi_select") and text is None:
        raise ValueError("多选题请使用 options 提交完整选择")
    cursor = prompt.get("cursor")
    if cursor is None:
        raise ValueError("无法确定光标位置，请打开终端核对")
    target_idx = option - 1
    steps: list[dict[str, Any]] = []
    delta = target_idx - cursor
    if delta > 0:
        steps.append({"keys": ["down"] * delta})
    elif delta < 0:
        steps.append({"keys": ["up"] * (-delta)})

    if text is not None and text.strip():
        label = choice["label"].lower()
        # Claude 的 Type something 直接编辑，Agy 的 Write-in 先进入单独的输入框。
        if label.startswith("type something"):
            if prompt.get("submit"):
                raise ValueError("Claude 多选自填需在终端核对并提交")
        else:
            if "esc back" in prompt["hints"].lower():
                raise ValueError("正在编辑自填内容，请在终端继续")
            steps.append({"keys": ["enter"]})
        steps.append({"text": text.strip(), "write_in": label.startswith("write-in")})
        steps.append({"keys": ["enter"]})
    else:
        steps.append({"keys": ["enter"]})
    return steps

"""questions.md：后台这一头的押注账本，一行一注。行首方括号里是回来看的日子和这一注的种类：
猜（对他的一个猜测）、查（一处反复回去看的地方怎么看）、说（哪天对一次开口的去向）、改（一次改规矩之后拿什么验）、
试（悄悄备好、等时机递一次的一条试探）、拼（哪天把这几天各处的行并排看一遍）。
日子、标准、了结都由主 Agent 自己定，到了它定的日子单独叫它回看一轮；系统只记客观的数、存改动前后的样子、把到期的行摆到它面前。
每一句发出去的话等去向的时候放在 waiting.md。了结的行都带着结果进 archive.md。"""
from __future__ import annotations

import bisect
import os
import re
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

# 跨线程文件读写锁：run_file_io 在不同工作线程上并发读写 questions/WATCH/inbox/archive/trail 时避免覆盖与重复归档
WATCH_IO_LOCK = threading.RLock()

GUESS, CHECK, SAID, CHANGE, TRY, JOIN = "猜", "查", "说", "改", "试", "拼"
# 「留意」里关于什么时候开口的规矩以这几个字开头
TIMING = "开口时机："
# 主 Agent 写在行首的结论 → 归档里的结果
VERDICTS = {"中": "押中", "不中": "押错", "接": "接成来源", "放": "放下", "留": "留下", "回": "改回"}
_ROW = re.compile(r"^- ((?:\[[^\]]*\]\s*)*)(.*?)(?:\s*〔回看 (\d+) 回〕)?$")
_TAG = re.compile(r"\[([^\]]*)\]")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_DONE = re.compile(r"^- (\d{4}-\d{2}-\d{2}) \[(.)\] (.*) → (\S+)$")
_SAID = re.compile(r"^(\S+) (\d\d-\d\d) (\d\d):\d\d「(.*)」$")
# 不是押注的那一节：它自己定的要数的东西；账本节用于承载押注行
_OWN = "我在数的"
LEDGER_SECTION = "## 账本"
_INBOX_EVENT_ID = re.compile(r"\] #(\w+)\b")
_INBOX_STAMP = re.compile(r"^- \[\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2})?\]")
WAITING, CHANGES = "waiting.md", "changes.md"
TALLY = "对一次开口的去向"
SIDE = "把这几天各处的行并排看一遍"
# 正文只是一个占位（图片、链接、卡片、附件等）的事件：待看里标出来，没拿到实际内容就划掉的放回去一次
OPAQUE = "正文只有占位，实际内容在别处"
_RETURNED = "〔上一轮没看到内容就划掉了，已放回〕"
_HOLE = re.compile(r"\[[^\[\]\s]{1,6}\]")
_LOGGED = re.compile(r"^- (\d\d:\d\d) #\w+ \[([^\]]+)\] (.*)$")
_BANDS = ((6, "早上"), (11, "午间"), (14, "下午"), (18, "晚上"), (22, "深夜"))
_OUTCOMES = ("点开", "看了", "划走", "没动静")


@dataclass(frozen=True, slots=True)
class Question:
    raw: str
    day: date | None
    text: str
    looks: int
    kind: str = GUESS
    verdict: str = ""

    # 认行用的主干：它回看时会改措辞和日期，问句本身一般不动
    @property
    def stem(self) -> str:
        return re.split(r"[？?：]", self.text, maxsplit=1)[0].strip()[:60]


def parse(content: str) -> list[Question]:
    found: list[Question] = []
    own = False
    for raw in content.splitlines():
        if raw.startswith("#"):
            own = _OWN in raw
            continue
        match = _ROW.fullmatch(raw.rstrip())
        if own or match is None or not match.group(2).strip():
            continue
        tags = _TAG.findall(match.group(1))
        stamp = next((_DAY.search(tag) for tag in tags if _DAY.search(tag)), None)
        try:
            day = date.fromisoformat(stamp.group(0)) if stamp else None
        except ValueError:
            day = None
        explicit_kind = next((tag for tag in tags if tag in (GUESS, CHECK, SAID, CHANGE, TRY, JOIN)), None)
        verdict_tag = next((tag for tag in tags if tag in VERDICTS), "")
        verdict = VERDICTS.get(verdict_tag, "")
        text = match.group(2).strip()
        if explicit_kind is not None:
            kind = explicit_kind
        elif verdict_tag == "接":
            kind = CHECK
        elif verdict_tag in ("留", "回"):
            kind = CHANGE
        elif verdict_tag == "放":
            # 缺省类型标签时按正文结构推断，避免 [查]/[试] 用 [放] 结案时被误归档为 [猜]
            if (
                "足迹里" in text
                or re.search(r"去了\s*\d+\s*轮", text)
                or re.match(r"^[^：]{1,40}：.*(?:巡检|停更|接成来源|不再看|停止追踪)", text)
            ):
                kind = CHECK
            elif text.count("｜") >= 2 or "我在试" in text or "退出条件" in text:
                kind = TRY
            else:
                kind = GUESS
        elif text == TALLY:
            kind = SAID
        elif text == SIDE:
            kind = JOIN
        else:
            kind = GUESS
        found.append(Question(raw, day, text, int(match.group(3) or 0), kind, verdict))
    return found


def _line(day: date, text: str, looks: int, kind: str = GUESS) -> str:
    return f"- [{day}]" + (f"[{kind}]" if kind != GUESS else "") + f" {text}" + (f" 〔回看 {looks} 回〕" if looks else "")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        with tmp.open("w", encoding="utf-8") as file:
            _ = file.write(text)
            file.flush()
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _rewrite(path: Path, content: str, swaps: Mapping[str, str | None]) -> bool:
    with WATCH_IO_LOCK:
        kept = [swaps.get(raw, raw) for raw in content.splitlines()]
        updated = "\n".join(row for row in kept if row is not None) + "\n"
        if updated == content:
            return True
        if _read(path) != content:
            return False
        _atomic_write(path, updated)
        return True


def _archive_entries(root: Path, entries: Sequence[tuple[date, str, str, str]]) -> None:
    """幂等批量落档到 archive.md：先写归档且按精确行去重，确保重试或崩溃恢复不丢不重。"""
    if not entries:
        return
    with WATCH_IO_LOCK:
        archive_path = root / "archive.md"
        existing = set(_read(archive_path).splitlines())
        to_append: list[str] = []
        for day, kind, text, result in entries:
            line = f"- {day} [{kind}] {text} → {result}"
            if line not in existing and line not in to_append:
                to_append.append(line)
        if to_append:
            archive_path.parent.mkdir(parents=True, exist_ok=True)
            with archive_path.open("a", encoding="utf-8") as file:
                _ = file.write("\n".join(to_append) + "\n")
                file.flush()


def _archive(root: Path, today: date, kind: str, text: str, result: str) -> None:
    _archive_entries(root, ((today, kind, text, result),))


def _archive_and_rewrite(
    root: Path,
    path: Path,
    content: str,
    swaps: Mapping[str, str | None],
    entries: Sequence[tuple[date, str, str, str]],
) -> bool:
    """先校验目标文件未被并发修改，再幂等落档 archive.md，最后原子替换源文件，杜绝先删后归档丢账风险。"""
    with WATCH_IO_LOCK:
        kept = [swaps.get(raw, raw) for raw in content.splitlines()]
        updated = "\n".join(row for row in kept if row is not None) + "\n"
        needs_write = updated != content
        if needs_write and _read(path) != content:
            return False
        _archive_entries(root, entries)
        if needs_write:
            if _read(path) != content:
                return False
            _atomic_write(path, updated)
        return True


def _done(root: Path, kind: str, since: date) -> list[tuple[date, str, str]]:
    found = [(date.fromisoformat(match[1]), match[3], match[4]) for row in _read(root / "archive.md").splitlines()
             if (match := _DONE.match(row)) and match[2] == kind]
    return [item for item in found if item[0] >= since]


# 系统自己对账的行另放一个文件，主 Agent 的回看轮不会轮到它们。
def _hold(root: Path, row: str) -> None:
    with WATCH_IO_LOCK:
        with (root / WAITING).open("a", encoding="utf-8") as file:
            _ = file.write(row + "\n")


# 给出今天该看的那一行：没写日子的行今天就看（日子要它自己定），高价值假设/规则验收优先于自动种下的 [查]，最早该看的优先，回看次数少的优先。
# 别的回合里顺手写了结论的行，这里一并收进归档（先校验再幂等写归档、最后原子改账本，既防并发重复也不丢账）。
def due(root: Path, today: date, only: str = "") -> tuple[Question | None, frozenset[str]]:
    with WATCH_IO_LOCK:
        path = root / "questions.md"
        content = _read(path)
        closed = [item for item in parse(content) if item.verdict]
        if closed:
            swaps: dict[str, str | None] = {}
            entries: list[tuple[date, str, str, str]] = []
            current_timing: list[str] | None = None
            for item in closed:
                if item.kind == CHANGE and item.verdict == VERDICTS["回"]:
                    expected_before = _snapshot_before_rules(root, item.text)
                    if expected_before is not None:
                        if current_timing is None:
                            current_timing = _timing(_read(root / "WATCH.md"))
                        if current_timing != expected_before:
                            swaps[item.raw] = _line(today, item.text, item.looks, CHANGE)
                            continue
                swaps[item.raw] = None
                entries.append((today, item.kind, item.text, item.verdict))
            _ = _archive_and_rewrite(root, path, content, swaps, entries)
        rows = parse(_read(path))
        ready = [item for item in rows if (item.day is None or item.day <= today) and (item.kind == only if only else item.kind != JOIN)]
        return min(ready, key=lambda item: (1 if item.kind == CHECK else 0, item.day or today, item.looks), default=None), frozenset(item.stem for item in rows)


# 一轮回看之后对账。写了结论的行带着结果归档；行不在了也是了结；它自己把日子定到了以后，就照它定的；
# 原样留着的记一回、明天再摆到它面前：什么时候放下由它定，但不能不定。
def settle(root: Path, asked: Question, today: date, before: frozenset[str]) -> str:
    with WATCH_IO_LOCK:
        path = root / "questions.md"
        content = _read(path)
        rows = parse(content)
        left = next((item for item in rows if item.kind == asked.kind and item.stem == asked.stem), None)
        if left is None:
            left = next((item for item in rows if item.stem == asked.stem), None)
        fresh = {item.raw: _line(item.day, item.text, asked.looks + 1, item.kind) for item in rows if item.stem not in before and not item.verdict and item.day}
        # [改] 选择 [回] 时，必须确认 WATCH.md 的开口时机规矩确实已恢复到快照「改之前」，否则拒绝错误归档
        if asked.kind == CHANGE and left is not None and left.verdict == VERDICTS["回"]:
            expected_before = _snapshot_before_rules(root, asked.text)
            if expected_before is not None and _timing(_read(root / "WATCH.md")) != expected_before:
                swaps = {**fresh, left.raw: _line(today + timedelta(days=1), left.text, asked.looks + 1, CHANGE)}
                _ = _rewrite(path, content, swaps)
                return "标了 [回] 但 WATCH.md 未恢复到改之前，明天再验"
        if left is None or left.verdict:
            swaps = {**fresh, **({left.raw: None} if left else {})}
            verdict_text = left.verdict if left else "了结"
            _ = _archive_and_rewrite(
                root,
                path,
                content,
                swaps,
                [(today, asked.kind, asked.text, verdict_text)],
            )
            return verdict_text + (f"，另添 {len(fresh)} 行" if fresh else "")
        if left.day is not None and left.day > today:
            _ = _rewrite(path, content, {left.raw: _line(left.day, left.text, asked.looks + 1, left.kind)})
            return f"它定在 {left.day} 再看"
        _ = _rewrite(path, content, {left.raw: _line(today + timedelta(days=1), left.text, asked.looks + 1, left.kind)})
        return "没有落定，明天再问"


# 这一行留下之后时间线上新记的行：他说过的话和状态变化，原样摘给回看轮，省得它自己去找。
def evidence(root: Path, today: date, days: int = 7, limit: int = 3000) -> str:
    floor = f"- [{today - timedelta(days=days)}"
    rows = [row for month in sorted({f"{today - timedelta(days=days):%Y-%m}", f"{today:%Y-%m}"})
            for row in _read(root / "timeline" / f"{month}.md").splitlines() if row.startswith("- [") and row[:13] >= floor]
    kept: list[str] = []
    for row in reversed(rows):
        if sum(len(item) + 1 for item in kept) + len(row) > limit:
            break
        kept.append(row[:300])
    return "\n".join(reversed(kept))


# 起头的两种行，都只在还没有的时候起，日子是今天，之后多久再看由它自己改：
# 足迹里去过不止一轮、它还没说过打算怎么看的地方（一次只起去得最多的那一处，且未回看 [查] 最多积压 3 条）；有了去向的数、还没约过哪天对数。
def seed(root: Path, visits: Mapping[str, tuple[int, str, str]], today: date) -> int:
    with WATCH_IO_LOCK:
        path = root / "questions.md"
        rows = parse(_read(path))
        archived_checks = {text.split("：", 1)[0] for _, text, _ in _done(root, CHECK, date.min)} | {
            text.split("：", 1)[0]
            for _, text, _ in _done(root, GUESS, date.min)
            if "足迹里" in text or re.search(r"去了\s*\d+\s*轮", text)
        }
        known = {item.stem for item in rows} | archived_checks
        pending_checks = sum(1 for item in rows if item.kind == CHECK and item.looks == 0)
        place = (
            max((item for item in visits.items() if item[1][0] > 1 and item[0] not in known), key=lambda item: item[1][0], default=None)
            if pending_checks < 3
            else None
        )
        added = [_line(today, f"{place[0]}：足迹里你去了 {place[1][0]} 轮，从 {place[1][1]} 到 {place[1][2]}。", 0, CHECK)] if place else []
        talked = [day for day, text, _ in _done(root, SAID, date.min) if text != TALLY]
        if talked and not any(item.kind == SAID for item in rows) and max(talked) > max([day for day, text, _ in _done(root, SAID, date.min) if text == TALLY], default=date.min):
            added.append(_line(today, TALLY, 0, SAID))
        raw_text = _read(path)
        lines = raw_text.splitlines()
        kept_lines = [line for line in lines if f"][{JOIN}]" not in line]
        removed_join = len(kept_lines) != len(lines)
        if added or removed_join:
            base = "\n".join(kept_lines).rstrip("\n") or "# 没想明白的事"
            if added:
                last_heading = next((line for line in reversed(kept_lines) if line.startswith("#")), "")
                if _OWN in last_heading:
                    extra = f"\n\n{LEDGER_SECTION}\n" + "\n".join(added)
                else:
                    extra = "\n" + "\n".join(added)
            else:
                extra = ""
            _atomic_write(path, base + extra + "\n")
        return len(added)


# 各处它自己定过怎么看的，接在足迹后面给每一轮看：还开着的行是它的打算，归档里的是已经了结的。
def marks(root: Path) -> str:
    plans = {item.stem: item.text.split("：", 1)[-1] + (f"（{item.day} 再议）" if item.day else "") for item in parse(_read(root / "questions.md")) if item.kind == CHECK and item.looks}
    done = {text.split("：", 1)[0]: "已接成来源，变了会自己进事件流" if result == VERDICTS["接"] else "已放下" for _, text, result in _done(root, CHECK, date.min)}
    both = {**done, **plans}
    tries = [item.text + (f"（{item.day} 回来看这条线）" if item.day else "") for item in parse(_read(root / "questions.md")) if item.kind == TRY]
    return "\n".join(filter(None, (
        "这些地方你自己定过怎么看，照着办：" + "；".join(f"{place}：{plan}" for place, plan in both.items()) + "。" if both else "",
        "你手上开着的试探（备好的东西等你自己写的时机到了才递，一条线一次只递一样；递了就在 watch/questions.md 那一行行尾记上哪天递的、递了什么）：\n"
        + "\n".join("- " + text for text in tries) if tries else "")))


# 后台回合说出去的每一句话记一注，等他那边报回去向。
def said(root: Path, now: datetime, label: str, texts: Iterable[str]) -> None:
    for text in texts:
        head = " ".join(text.split())[:40].replace("」", "")
        _hold(root, _line(now.date() + timedelta(days=1), f"{label.split('（')[0].replace(' ', '')} {now:%m-%d %H:%M}「{head}」", 0, SAID))


# 对账：他那边报回来的去向（看了多久、点开、划走）按话的开头认到对应的那一注上；过了一天还没有任何去向的记成没动静。
def observe(root: Path, seen: Iterable[Mapping[str, object]], today: date) -> int:
    with WATCH_IO_LOCK:
        path = root / WAITING
        content = _read(path)
        reports = [(str(item.get("head", "")), str(item.get("observed", "")), item.get("ms")) for item in seen]
        swaps: dict[str, str | None] = {}
        to_archive: list[tuple[str, str]] = []
        for row in parse(content):
            match = _SAID.match(row.text)
            if row.kind != SAID or match is None:
                continue
            hits = [(did, ms) for head, did, ms in reports if head and (match[4].startswith(head[:20]) or head.startswith(match[4][:20]))]
            result = ("点开" if any(did == "open" for did, _ in hits)
                      else "看了" if any(did == "seen" and isinstance(ms, int) and ms >= 2000 for did, ms in hits)
                      else "划走" if hits else "没动静" if row.day is not None and row.day <= today else "")
            if result:
                swaps[row.raw] = None
                to_archive.append((row.text, result))
        if swaps and _archive_and_rewrite(
            root,
            path,
            content,
            swaps,
            [(today, SAID, text, result) for text, result in to_archive],
        ):
            return len(swaps)
        return 0


_SAID_AT = re.compile(r"^(\S+) (\d\d)-(\d\d) (\d\d):(\d\d)「(.*)」$")
_TIMELINE_USER = re.compile(r"^- \[(\d{4}-\d{2}-\d{2}) [^\]]+? (\d\d):(\d\d)\] 他说：")


def _parse_said_moment(ref_day: date, month: int, dom: int, hour: int, minute: int) -> datetime | None:
    year = ref_day.year
    try:
        candidate = date(year, month, dom)
    except ValueError:
        return None
    if candidate > ref_day + timedelta(days=30):
        try:
            candidate = date(year - 1, month, dom)
        except ValueError:
            return None
    try:
        return datetime(candidate.year, candidate.month, candidate.day, hour, minute)
    except ValueError:
        return None


def _timeline_user_moments(root: Path, months: set[str]) -> list[datetime]:
    tl_dir = root / "timeline"
    if not tl_dir.is_dir():
        return []
    moments: list[datetime] = []
    for ym in sorted(months):
        path = tl_dir / f"{ym}.md"
        if not path.is_file():
            continue
        for line in _read(path).splitlines():
            m = _TIMELINE_USER.match(line)
            if m is None:
                continue
            try:
                moments.append(datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}:{m.group(3)}"))
            except ValueError:
                continue
    moments.sort()
    return moments


# 说出去的话的反馈统计：客户端真回传过阅读回执时按回执报数；若全为「没动静」（埋点未上报假阴性），
# 停用失真口径，改按 watch/timeline/ 中推后 30m/60m/120m 用户发声统计。
def stats(root: Path) -> str:
    records: list[tuple[datetime, str, str, str]] = []
    seen_keys: set[tuple[datetime, str]] = set()
    for day, text, result in _done(root, SAID, date.min):
        m = _SAID_AT.match(text)
        if m is None:
            continue
        dt = _parse_said_moment(day, int(m[2]), int(m[3]), int(m[4]), int(m[5]))
        if dt is None:
            continue
        key = (dt, m[6])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        records.append((dt, m[6], result, day.isoformat()))
    for row in parse(_read(root / WAITING)):
        if row.kind != SAID:
            continue
        m = _SAID_AT.match(row.text)
        if m is None:
            continue
        ref = (row.day - timedelta(days=1)) if row.day is not None else date.today()
        dt = _parse_said_moment(ref, int(m[2]), int(m[3]), int(m[4]), int(m[5]))
        if dt is None:
            continue
        key = (dt, m[6])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        records.append((dt, m[6], "", ref.isoformat()))
    if not records:
        return ""

    min_day = min(r[0].date() for r in records)
    max_day = max(r[0].date() for r in records)
    has_real_receipt = any(r[2] in ("点开", "看了", "划走") for r in records)

    if has_real_receipt:
        counts: dict[str, dict[str, int]] = {}
        for dt, _, result, _ in records:
            if not result:
                continue
            band = next((name for start, name in reversed(_BANDS) if dt.hour >= start), "深夜")
            counts.setdefault(band, {})[result] = counts.setdefault(band, {}).get(result, 0) + 1
        if counts:
            rows = [
                f"- {band}：共 {sum(counts[band].values())} 条，"
                + "、".join(f"{name} {counts[band][name]}" for name in _OUTCOMES if counts[band].get(name))
                for _, band in _BANDS
                if band in counts
            ]
            return f"你主动说出去的话的去向（{min_day} 到 {max_day}，他那边的界面报回来、系统数的；逐条在 watch/archive.md）：\n" + "\n".join(rows)

    months: set[str] = set()
    for dt, _, _, _ in records:
        months.add(f"{dt:%Y-%m}")
        next_day = dt + timedelta(hours=3)
        months.add(f"{next_day:%Y-%m}")
    user_moments = _timeline_user_moments(root, months)
    if not user_moments:
        return (
            f"主动消息反馈（{min_day} 到 {max_day}，共 {len(records)} 条）："
            "界面阅读回执未上报，且暂无 watch/timeline/ 发声记录可对照（已停用失真的「没动静」计数）。"
        )

    band_totals: dict[str, list[int]] = {}
    for dt, _, _, _ in records:
        band = next((name for start, name in reversed(_BANDS) if dt.hour >= start), "深夜")
        bucket = band_totals.setdefault(band, [0, 0, 0, 0])  # total, <=30m, <=60m, <=120m
        bucket[0] += 1
        idx = bisect.bisect_left(user_moments, dt)
        if idx < len(user_moments):
            delta_min = (user_moments[idx] - dt).total_seconds() / 60.0
            if delta_min <= 30.0:
                bucket[1] += 1
            if delta_min <= 60.0:
                bucket[2] += 1
            if delta_min <= 120.0:
                bucket[3] += 1
    rows = [
        f"- {band}：共 {band_totals[band][0]} 条，30m内发声 {band_totals[band][1]} / 60m内 {band_totals[band][2]} / 120m内 {band_totals[band][3]}"
        for _, band in _BANDS
        if band in band_totals
    ]
    return (
        f"主动消息与时间线发声对照（{min_day} 到 {max_day}，共 {len(records)} 条；"
        "界面阅读回执未上报，已停用「没动静」失真口径，改按 watch/timeline/ 推后发声统计）：\n"
        + "\n".join(rows)
    )


def guess_summary(root: Path, today: date) -> str:
    """统计 [猜] 的归档押中/押错与当前开放/到期数，统一口径供 loop_ledger.md 展示。"""
    done = _done(root, GUESS, date.min)
    hit = sum(1 for _, _, res in done if res == VERDICTS["中"])
    miss = sum(1 for _, _, res in done if res == VERDICTS["不中"])
    other = len(done) - hit - miss
    active = [item for item in parse(_read(root / "questions.md")) if item.kind == GUESS and not item.verdict]
    overdue = sum(1 for item in active if item.day is None or item.day <= today)
    if not done and not active:
        return ""
    parts = [f"已归档 {len(done)} 条（押中 {hit} / 押错 {miss}" + (f" / 其他 {other}" if other else "") + "）"]
    parts.append(f"当前开放 {len(active)} 条（到期 {overdue} 条）")
    return "行为假设押注（[猜]，归档口径为 archive.md 的「押中/押错」）：" + "；".join(parts) + "。"


def _timing(text: str) -> list[str]:
    return [row.strip() for row in text.partition("## 留意")[2].splitlines() if row.strip().startswith("- ") and TIMING in row]


def timing_rules(text: str) -> list[str]:
    return _timing(text)


def _snapshot_blocks(root: Path) -> list[str]:
    raw = _read(root / CHANGES).strip()
    if not raw:
        return []
    blocks: list[str] = []
    current: list[str] = []
    for line in raw.splitlines():
        if line.startswith("## ") and current:
            blocks.append("\n".join(current).strip())
            current = [line]
        else:
            current.append(line)
    if current:
        blocks.append("\n".join(current).strip())
    return [b for b in blocks if b]


def _find_snapshot(root: Path, target: str = "") -> str:
    blocks = _snapshot_blocks(root)
    if not blocks:
        return ""
    if target:
        stem = re.split(r"[？?：]", target, maxsplit=1)[0].strip()[:60]
        short = target.strip()[:40]
        for block in reversed(blocks):
            header = block.splitlines()[0]
            if (stem and stem in header) or (short and short in header):
                return block
    return blocks[-1]


def _snapshot_before_rules(root: Path, target: str = "") -> list[str] | None:
    block = _find_snapshot(root, target)
    if not block:
        return None
    before_lines: list[str] = []
    in_before = False
    for line in block.splitlines():
        stripped = line.strip()
        if stripped == "改之前：":
            in_before = True
            continue
        if stripped == "改之后：":
            break
        if in_before and stripped:
            before_lines.append(stripped)
    if not in_before:
        return None
    if before_lines == ["（没有）"]:
        return []
    return [line for line in before_lines if line != "（没有）"]


# 开口时机的规矩怎么改、凭多少证据改都由它定，只有一条：改了就得在账本里挂一行 [改]，写明哪天回来拿什么数验；
# 到期回验选择 [回] 时，须把 WATCH.md 恢复到对应快照的「改之前」，才会放行改回。
# 挂了，把改动前后的样子存进 changes.md，到期摆给它看；没挂或未按快照恢复，这一轮的改动退回。
def contract(
    root: Path,
    orders_before: str,
    rows_before: str,
    today: date,
    free: bool = True,
    *,
    baseline_timing: Sequence[str] | None = None,
    reverting: Question | None = None,
) -> str:
    with WATCH_IO_LOCK:
        path = root / "WATCH.md"
        now = _read(path)
        old = list(baseline_timing) if baseline_timing is not None else _timing(orders_before)
        new = _timing(now)
        if old == new:
            return ""
        before_rows = parse(rows_before)
        current_rows = parse(_read(root / "questions.md"))
        known = {item.raw for item in before_rows}

        # 路径 1：到期 [改] 的合法 [回] 恢复（按对应快照的「改之前」校验，匹配才放行）
        reverted_candidates: list[Question] = []
        if free:
            open_change_stems = {item.stem for item in before_rows if item.kind == CHANGE and not item.verdict}
            if reverting is not None and reverting.kind == CHANGE:
                open_change_stems.add(reverting.stem)
            reverted_candidates = [
                item
                for item in current_rows
                if item.verdict == VERDICTS["回"]
                and (item.kind == CHANGE or item.stem in open_change_stems)
                and item.stem in open_change_stems
            ]
            for rev_item in reverted_candidates:
                expected_before = _snapshot_before_rules(root, rev_item.text)
                if expected_before is not None:
                    if new == expected_before:
                        return "开口的规矩已按快照改回"
                elif reverting is not None and reverting.kind == CHANGE and rev_item.stem == reverting.stem:
                    return "开口的规矩已按回验改回"

        # 路径 2：free 回合新增未来日期的 [改] 行
        new_changes = [
            item
            for item in current_rows
            if item.kind == CHANGE and item.raw not in known and item.day is not None and item.day > today
        ]
        if free and new_changes:
            label = " ".join(new_changes[-1].text.split())[:80]
            header = f"## {today}｜{label}" if label else f"## {today}"
            with (root / CHANGES).open("a", encoding="utf-8") as file:
                _ = file.write(f"{header}\n改之前：\n" + "\n".join(old or ["（没有）"]) + "\n改之后：\n" + "\n".join(new or ["（没有）"]) + "\n")
            return "改了开口的规矩，已存下改动前后的样子"

        # 路径 3：未挂未来 [改] 且不满足快照回退，退回 WATCH.md 的开口时机行
        kept = [row for row in now.splitlines() if not (TIMING in row and row.strip() not in old)]
        restored = "\n".join(kept).rstrip("\n") + "\n" + "".join(row + "\n" for row in old if row not in new)
        _atomic_write(path, restored)
        if free and reverted_candidates:
            return "标了 [回] 但改后的规矩与快照「改之前」不一致，已退回"
        return "开口的规矩改了却没有挂验证的那一行，已退回" if free else "这一轮不是改开口规矩的时候（他没说过话，也不是对数的那一轮），已退回"


# 对应改动前后的样子（优先按条目主干匹配，兼容旧格式回退到最近一次），给到期验证的那一轮看。
def snapshot(root: Path, target: str = "") -> str:
    return _find_snapshot(root, target)


def opaque(text: str) -> bool:
    return bool(_HOLE.search(text)) and len(re.sub(r"\W", "", _HOLE.sub("", text))) <= 6


# 待看里标着只有占位的行，这一轮没看到任何画面就被划掉了：头一回放回待看（并刷新入队时间），再有一回记进 unseen.md，留给并排回看。
def _refresh_inbox_stamp(row: str, now: datetime | None) -> str:
    if now is None:
        return row
    stamp = f"- [{now:%Y-%m-%d %H:%M}]"
    if _INBOX_STAMP.match(row):
        return _INBOX_STAMP.sub(stamp, row, count=1)
    if row.startswith("- "):
        return f"{stamp} {row[2:]}"
    return f"{stamp} {row}"


def shelve(root: Path, inbox_before: str, looked: bool, today: date, *, now: datetime | None = None) -> str:
    with WATCH_IO_LOCK:
        path = root / "inbox.md"
        left = _read(path)
        left_lines = left.splitlines()
        gone: list[str] = []
        for row in inbox_before.splitlines():
            if OPAQUE not in row:
                continue
            m_id = _INBOX_EVENT_ID.search(row)
            if m_id is not None:
                marker = f"#{m_id.group(1)}"
                still_there = any(re.search(rf"{re.escape(marker)}(?:\s|$)", line) for line in left_lines)
            else:
                still_there = row in left_lines
            if not still_there:
                gone.append(row)
        if looked or not gone:
            return ""
        back = [_refresh_inbox_stamp(row, now) + _RETURNED for row in gone if _RETURNED not in row]
        if back:
            _ = path.write_text((left or "# 待看\n").rstrip("\n") + "\n" + "\n".join(back) + "\n", encoding="utf-8")
        with (root / "unseen.md").open("a", encoding="utf-8") as file:
            file.writelines(f"- {today} {row[2:].replace(_RETURNED, '')}\n" for row in gone if _RETURNED in row)
        return f"{len(gone)} 条只有占位的事件没看到内容就被划掉了" + ("，已放回待看" if back else "，记进了没看清的那一堆")


def _pairs(text: str) -> set[str]:
    return {text[i:i + 2] for i in range(len(text) - 1) if text[i:i + 2].isalnum()}


_SIDE_SOURCE = re.compile(r"^- \d\d-\d\d \d\d:\d\d \[([^\]]+)\]")


def balance_event_lines(rows: list[str], limit: int) -> list[str]:
    """在预算内按来源轮转（最新优先）抽取跨源事件行，再恢复按时间升序，防止单一高频源挤光其他来源。"""
    if not rows or limit <= 0:
        return []
    if sum(len(row) + 1 for row in rows) <= limit:
        return list(rows)
    # 每个来源内部保留最新优先的索引序列，来源按各自最新事件的新近度排序
    buckets: dict[str, list[int]] = {}
    for idx in range(len(rows) - 1, -1, -1):
        match = _SIDE_SOURCE.match(rows[idx])
        source = match.group(1) if match else ""
        buckets.setdefault(source, []).append(idx)
    order = list(buckets.keys())
    cursors = {src: 0 for src in order}
    picked_indices: list[int] = []
    size = 0
    while True:
        progressed = False
        for src in order:
            pos = cursors[src]
            items = buckets[src]
            if pos >= len(items):
                continue
            idx = items[pos]
            cursors[src] = pos + 1
            add = len(rows[idx]) + (1 if picked_indices else 0)
            if picked_indices and size + add > limit:
                continue
            if not picked_indices and add > limit:
                picked_indices.append(idx)
                return [rows[idx][:limit]]
            picked_indices.append(idx)
            size += add
            progressed = True
        if not progressed:
            break
    picked_indices.sort()
    return [rows[idx] for idx in picked_indices]


# 并排回看的材料，只摆不判：这几天他说过的话；各来源记下的每一行（同一来源同一标题的折成一行，带上值班员引过的原话）；
# 没看清就划掉的事件；他说的话和之前被放过的行之间字面上对得上的几处。
def side(root: Path, today: date, days: int = 3, limit: int = 30000) -> str:
    since = today - timedelta(days=days)
    spoken = [row[:260] for month in sorted({f"{since:%Y-%m}", f"{today:%Y-%m}"}) for row in _read(root / "timeline" / f"{month}.md").splitlines()
              if "] 他说：" in row and row[3:13] >= str(since)]
    folded: dict[tuple[str, str], list[str]] = {}
    first_seen: dict[tuple[str, str], tuple[date, str]] = {}
    for i in range(days + 1):
        day_i = since + timedelta(days=i)
        for row in _read(root / "log" / f"{day_i}.md").splitlines():
            if match := _LOGGED.match(row):
                title, _, why = match[3].partition(" → ")
                key = (match[2], title)
                first_seen.setdefault(key, (day_i, match[1]))
                folded.setdefault(key, []).extend([f"{day_i:%m-%d} {match[1]}", *re.findall(r"「[^」]{2,80}」", why)])
    ordered_items = sorted(folded.items(), key=lambda pair: (first_seen[pair[0]], pair[0][0], pair[0][1]))
    rows = [
        f"- {marks[0]} [{source}] {title[:160]}" + (f" ×{times}" if (times := sum(not mark.startswith("「") for mark in marks)) > 1 else "")
        + "".join(dict.fromkeys(mark for mark in marks if mark.startswith("「")))
        for (source, title), marks in ordered_items
    ]
    rows = balance_event_lines(rows, limit)
    common: dict[str, int] = {}
    for row in rows:
        for pair in _pairs(row[14:]):
            common[pair] = common.get(pair, 0) + 1
    echoes = sorted(((len(shared), said, row) for said in spoken for row in rows
                     if len(shared := {pair for pair in _pairs(said.split("他说：", 1)[1]) if common.get(pair, 9) <= 3} & _pairs(row[14:])) >= 2), reverse=True)[:5]
    unseen = _read(root / "unseen.md").splitlines()[-10:]
    return "\n\n".join(filter(None, (
        "他这几天说过的话（从旧到新）：\n" + "\n".join(spoken[-40:]) if spoken else "",
        "这几天各来源记下的行（按时间；同一来源同一标题的折成一行，「」里是值班员当时引的原话）：\n" + "\n".join(rows) if rows else "",
        "没看到内容就被划掉的：\n" + "\n".join(unseen) if unseen else "",
        "他说的话和记下的行，字面上对得上的几处（系统只对字，不懂意思）：\n" + "\n".join(f"- {said[2:]}\n  ↔ {row[2:]}" for _, said, row in echoes) if echoes else "")))


# 这些天说出去的话各自的去向，原样逐条给验一条试探的那一轮：哪句是这条线的由它自己认。
def sent(root: Path, today: date, days: int = 30) -> str:
    return "\n".join(f"- {text} → {result}" for _, text, result in _done(root, SAID, today - timedelta(days=days)) if text != TALLY)

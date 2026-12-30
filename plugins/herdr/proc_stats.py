"""采集本机或远端 Linux 机器的 Herdr 窗格进程资源占用与系统内存概况。这个文件也随轻桥在目标机器执行。"""
import os
from pathlib import Path
from typing import Any

# 常规伴生进程（shell、agent 本体、herdr 轻桥/MCP），不视为活跃后台子任务
_REGULAR_SHELLS = frozenset({"zsh", "bash", "fish", "sh", "dash", "tmux"})
_AGENT_PROCS = frozenset({"codex", "codex-linux-san", "agy", "claude", "opencode"})
_BRIDGE_CMD_MARKERS = ("mcp-server.py", "akashic-herdr", "remote_bridge", "herdr")


def _read_meminfo() -> dict[str, float]:
    """读取 /proc/meminfo，返回 GiB 级别的可用内存与 Swap 占用。"""
    vals: dict[str, int] = {}
    try:
        text = Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        parts = v.strip().split()
        if parts and parts[0].isdigit():
            vals[k] = int(parts[0])
    total_kb = vals.get("MemTotal", 0)
    avail_kb = vals.get("MemAvailable", 0)
    swap_total_kb = vals.get("SwapTotal", 0)
    swap_free_kb = vals.get("SwapFree", 0)
    out: dict[str, float] = {}
    if total_kb > 0:
        out["mem_total_gib"] = round(total_kb / (1024 * 1024), 1)
        out["mem_avail_gib"] = round(avail_kb / (1024 * 1024), 1)
    if swap_total_kb > 0:
        out["swap_total_gib"] = round(swap_total_kb / (1024 * 1024), 1)
        out["swap_used_gib"] = round(max(0, swap_total_kb - swap_free_kb) / (1024 * 1024), 1)
    return out


def _read_uptime_seconds() -> float | None:
    try:
        raw = Path("/proc/uptime").read_text(encoding="utf-8", errors="ignore").split()
        return float(raw[0]) if raw else None
    except (OSError, ValueError):
        return None


def _read_pane_env(pid: int) -> str:
    try:
        data = Path("/proc", str(pid), "environ").read_bytes()
    except OSError:
        return ""
    idx = data.find(b"HERDR_PANE_ID=")
    if idx < 0:
        return ""
    if idx > 0 and data[idx - 1] != 0:
        return ""
    start = idx + len(b"HERDR_PANE_ID=")
    end = data.find(b"\x00", start)
    val = data[start:] if end < 0 else data[start:end]
    if 0 < len(val) <= 64:
        return val.decode("utf-8", errors="ignore")
    return ""


def _read_cmdline(pid: int) -> str:
    try:
        raw = Path("/proc", str(pid), "cmdline").read_bytes()
    except OSError:
        return ""
    if not raw:
        return ""
    return raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip()


def collect_proc_stats() -> dict[str, Any]:
    """一次扫描 /proc，按 HERDR_PANE_ID 归集每个窗格的内存、运行时长与非伴生后台子进程。"""
    memory = _read_meminfo()
    uptime_s = _read_uptime_seconds()
    try:
        clk_tck = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError):
        clk_tck = 100

    procs: dict[int, dict[str, Any]] = {}
    try:
        proc_entries = list(Path("/proc").iterdir())
    except OSError:
        return {"memory": memory, "panes": {}}

    for entry in proc_entries:
        name = entry.name
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            stat_raw = (entry / "stat").read_bytes()
            rparen = stat_raw.rfind(b")")
            if rparen < 0:
                continue
            lparen = stat_raw.find(b"(")
            comm = stat_raw[lparen + 1 : rparen].decode("utf-8", errors="ignore") if lparen >= 0 else ""
            fields = stat_raw[rparen + 2 :].split()
            if len(fields) < 20:
                continue
            ppid = int(fields[1])
            start_ticks = int(fields[19])
        except (OSError, ValueError):
            continue

        rss_kb = 0
        swap_kb = 0
        try:
            status_text = (entry / "status").read_text(encoding="utf-8", errors="ignore")
            for line in status_text.splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        rss_kb = int(parts[1])
                elif line.startswith("VmSwap:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        swap_kb = int(parts[1])
        except OSError:
            pass

        pane_id = _read_pane_env(pid)
        age_s: float | None = None
        if uptime_s is not None and clk_tck > 0:
            age_s = max(0.0, uptime_s - (start_ticks / clk_tck))
        procs[pid] = {
            "pid": pid,
            "ppid": ppid,
            "comm": comm,
            "rss_kb": rss_kb,
            "swap_kb": swap_kb,
            "pane_id": pane_id,
            "age_s": age_s,
        }

    # 若子进程清除了环境变量，沿 ppid 向上归属到带 HERDR_PANE_ID 的祖先窗格
    resolved_pane: dict[int, str] = {}
    for pid, info in procs.items():
        cur = pid
        seen: set[int] = set()
        found = ""
        while cur in procs and cur not in seen:
            seen.add(cur)
            p_id = procs[cur]["pane_id"]
            if p_id:
                found = p_id
                break
            cur = procs[cur]["ppid"]
        if found:
            resolved_pane[pid] = found

    panes: dict[str, dict[str, Any]] = {}
    for pid, pane_id in resolved_pane.items():
        info = procs[pid]
        bucket = panes.setdefault(
            pane_id,
            {"rss_kb": 0, "swap_kb": 0, "proc_count": 0, "max_age_s": 0.0, "bg_children": []},
        )
        bucket["rss_kb"] += info["rss_kb"]
        bucket["swap_kb"] += info["swap_kb"]
        bucket["proc_count"] += 1
        age_s = info["age_s"]
        if age_s is not None and age_s > bucket["max_age_s"]:
            bucket["max_age_s"] = age_s

        comm = info["comm"]
        if comm and comm not in _REGULAR_SHELLS and comm not in _AGENT_PROCS:
            cmdline = _read_cmdline(pid)
            if any(marker in cmdline for marker in _BRIDGE_CMD_MARKERS):
                continue
            label = comm
            if label not in bucket["bg_children"] and len(bucket["bg_children"]) < 4:
                bucket["bg_children"].append(label)

    formatted_panes: dict[str, dict[str, Any]] = {}
    for pane_id, b in panes.items():
        entry_out: dict[str, Any] = {
            "rss_mb": round(b["rss_kb"] / 1024, 1),
            "swap_mb": round(b["swap_kb"] / 1024, 1),
            "proc_count": b["proc_count"],
            "age_hours": round(b["max_age_s"] / 3600, 1),
        }
        if b["bg_children"]:
            entry_out["bg_children"] = b["bg_children"]
        formatted_panes[pane_id] = entry_out

    return {"memory": memory, "panes": formatted_panes}

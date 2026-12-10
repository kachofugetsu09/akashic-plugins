"""远端机器 SSH 单文件轻桥客户端：一条 stdio NDJSON 管道复用 RPC、事件流、Transcript 增量读与图片上传。"""
from __future__ import annotations

import asyncio
import base64
import json
import secrets
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

from .model_catalog import PROBE_SOURCE
from .protocol import (
    EVENT_KINDS,
    PANE_EVENT_KINDS,
    PANE_TOPOLOGY_EVENTS,
    HerdrError,
    HerdrTimeoutError,
    HerdrUnavailableError,
    MAX_LINE_BYTES,
    MachineConfig,
)

EventCallback = Callable[[dict[str, Any]], Coroutine[Any, Any, None]]

REMOTE_BRIDGE_SCRIPT = PROBE_SOURCE + r'''
import base64, json, os, re, secrets, shutil, socket, sqlite3, subprocess, sys, threading, time
from datetime import datetime, timezone
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urlparse

_CFG = json.loads(base64.b64decode(sys.argv[2]).decode("utf-8"))
EVENT_KINDS = _CFG["event_kinds"]
PANE_EVENT_KINDS = _CFG.get("pane_event_kinds") or []
PANE_TOPOLOGY_EVENTS = set(_CFG.get("pane_topology_events") or [])
SESSION = _CFG["session"]
EXPLICIT_SOCK = _CFG["socket_path"]
HERDR_BIN = _CFG["herdr_bin"]
OUT_LOCK = threading.Lock()

def emit(obj):
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with OUT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()

def sock_path():
    if EXPLICIT_SOCK:
        return Path(EXPLICIT_SOCK).expanduser()
    cfg = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "herdr"
    return cfg / "herdr.sock" if (not SESSION or SESSION == "default") else cfg / "sessions" / SESSION / "herdr.sock"

def rpc_once(method, params, timeout=10.0):
    sp = sock_path()
    if not sp.exists():
        raise RuntimeError(f"herdr_unavailable:socket not found {sp}")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(sp))
        req = json.dumps({"id": secrets.token_hex(4), "method": method, "params": params or {}}) + "\n"
        s.sendall(req.encode("utf-8"))
        buf = bytearray()
        while True:
            ch = s.recv(65536)
            if not ch:
                break
            buf.extend(ch)
            if b"\n" in ch:
                break
        line = bytes(buf).split(b"\n", 1)[0]
        if not line:
            raise RuntimeError("herdr_unavailable:empty response")
        msg = json.loads(line.decode("utf-8", errors="replace"))
        if msg.get("error"):
            err = msg["error"]
            raise RuntimeError(f"{err.get('code','error')}:{err.get('message','error')}")
        return msg.get("result") or {}
    finally:
        s.close()

def ensure_server():
    if sock_path().exists():
        try:
            rpc_once("ping", {}, 2.0)
            return {"ok": True}
        except Exception:
            pass
    env = dict(os.environ)
    extra_bins = [str(Path.home() / ".local" / "bin"), str(Path.home() / ".cargo" / "bin"), "/usr/local/bin"]
    cur_path = env.get("PATH", "")
    parts = [p for p in extra_bins if p not in cur_path.split(":")]
    if parts:
        env["PATH"] = ":".join(parts + ([cur_path] if cur_path else []))
    binary = HERDR_BIN or shutil.which("herdr", path=env["PATH"]) or str(Path.home() / ".local" / "bin" / "herdr")
    if not Path(binary).exists():
        raise RuntimeError("herdr_unavailable:herdr binary not found on remote host")
    cmd = [binary]
    if SESSION and SESSION != "default":
        cmd.extend(["--session", SESSION])
    cmd.append("server")
    subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(40):
        time.sleep(0.15)
        if sock_path().exists():
            try:
                rpc_once("ping", {}, 1.5)
                return {"ok": True}
            except Exception:
                pass
    raise RuntimeError("herdr_unavailable:failed to start remote herdr server")

def _extract_pane_ids(snap):
    seen = set()
    out = []
    def add(pid):
        if isinstance(pid, str):
            c = pid.strip()
            if c and c not in seen:
                seen.add(c)
                out.append(c)
    for ag in (snap or {}).get("agents") or []:
        if isinstance(ag, dict):
            add(ag.get("pane_id"))
    for ws in (snap or {}).get("workspaces") or []:
        if not isinstance(ws, dict):
            continue
        for tab in ws.get("tabs") or []:
            if not isinstance(tab, dict):
                continue
            for pane in tab.get("panes") or []:
                if isinstance(pane, dict):
                    add(pane.get("pane_id"))
    return out

def start_sub_thread():
    def loop():
        include_panes = True
        while True:
            s = None
            try:
                sp = sock_path()
                if not sp.exists():
                    time.sleep(1.5)
                    continue
                pane_ids = []
                if include_panes and PANE_EVENT_KINDS:
                    try:
                        pane_ids = _extract_pane_ids((rpc_once("session.snapshot", {}, 5.0) or {}).get("snapshot"))
                    except Exception:
                        pane_ids = []
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(str(sp))
                subs = [{"type": k} for k in EVENT_KINDS]
                if include_panes:
                    for pid in pane_ids:
                        for k in PANE_EVENT_KINDS:
                            subs.append({"type": k, "pane_id": pid})
                s.sendall((json.dumps({"id": "sub", "method": "events.subscribe", "params": {"subscriptions": subs}}) + "\n").encode("utf-8"))
                fh = s.makefile("rb")
                ack_raw = fh.readline()
                if not ack_raw:
                    raise RuntimeError("subscribe ack empty")
                ack = json.loads(ack_raw.decode("utf-8", errors="replace"))
                if ack.get("error"):
                    err = ack["error"]
                    code = str(err.get("code") or "subscribe_failed")
                    if include_panes and pane_ids and code in ("pane_not_found", "invalid_request"):
                        include_panes = False
                        s.close()
                        continue
                    raise RuntimeError(f"{code}:{err.get('message') or 'subscribe failed'}")
                include_panes = True
                emit({"kind": "ready"})
                for raw in fh:
                    if not raw:
                        break
                    try:
                        ev = json.loads(raw.decode("utf-8", errors="replace"))
                    except Exception:
                        continue
                    if isinstance(ev, dict) and isinstance(ev.get("event"), str):
                        emit({"kind": "event", "payload": ev})
                        if ev["event"] in PANE_TOPOLOGY_EVENTS:
                            break
                s.close()
            except Exception as exc:
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass
                emit({"kind": "sub_error", "message": str(exc)})
                time.sleep(1.5)
    t = threading.Thread(target=loop, daemon=True)
    t.start()

_SESS_ID_RE = re.compile(r"^[0-9a-fA-F-]{6,80}$")
_AGY_ISO_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$")
_CODEX_ROLLOUT_ID_RE = re.compile(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})(?=\.jsonl$)")

def _pane_matches_env(want, env_raw):
    for item in env_raw.split(b"\x00"):
        if item.startswith(b"HERDR_PANE_ID="):
            if item[14:].decode("utf-8", errors="ignore").strip() == want:
                return True
        elif item.startswith(b"HC_TERMINAL_ID="):
            raw = item[15:].decode("utf-8", errors="ignore").strip()
            if raw and (raw == want or (raw if raw.startswith("hc:") else f"hc:{raw}") == want):
                return True
    return False

def _scan_proc(agent, pane_id, _cwd=""):
    proc_root = Path("/proc")
    want = (pane_id or "").strip()
    if not want or not proc_root.is_dir():
        return None, False
    pane_seen = False
    best_val = None
    best_mtime = -1.0
    try:
        entries = [d for d in proc_root.iterdir() if d.name.isdigit()]
    except OSError:
        return None, False
    for pdir in entries:
        try:
            cmdline = (pdir / "cmdline").read_bytes().decode("utf-8", errors="ignore").lower()
        except OSError:
            continue
        if agent == "codex" and "codex" not in cmdline:
            continue
        if agent == "agy" and "agy" not in cmdline and "antigravity" not in cmdline:
            continue
        try:
            env_raw = (pdir / "environ").read_bytes()
        except OSError:
            continue
        if not _pane_matches_env(want, env_raw):
            continue
        pane_seen = True
        try:
            for fd in (pdir / "fd").iterdir():
                try:
                    target = os.readlink(fd)
                except OSError:
                    continue
                if agent == "codex" and "/sessions/" in target and target.endswith(".jsonl") and "rollout-" in target:
                    tp = Path(target)
                    if tp.is_file():
                        try:
                            mt = tp.stat().st_mtime
                        except OSError:
                            mt = 0.0
                        if best_val is None or mt > best_mtime:
                            best_val, best_mtime = target, mt
                elif agent == "agy" and "/presence/" in target and target.endswith(".lock"):
                    cid = Path(target).stem.lower()
                    if _SESS_ID_RE.match(cid):
                        try:
                            mt = Path(target).stat().st_mtime
                        except OSError:
                            mt = 0.0
                        if best_val is None or mt > best_mtime:
                            best_val, best_mtime = cid, mt
        except OSError:
            continue
    return best_val, pane_seen

def _agy_roots():
    roots = []
    for k in ("ANTIGRAVITY_APP_DATA_DIR", "JETSKI_APP_DATA_DIR"):
        v = os.environ.get(k, "").strip()
        if v:
            p = Path(v).expanduser()
            if p.is_dir() and p not in roots:
                roots.append(p)
    gd = Path(os.environ.get("ANTIGRAVITY_GEMINI_DIR") or (Path.home() / ".gemini"))
    for rn in ("antigravity-cli", "antigravity"):
        p = gd / rn
        if p.is_dir() and p not in roots:
            roots.append(p)
    if gd.is_dir():
        try:
            for child in gd.iterdir():
                if child.is_dir() and child not in roots and ((child / "brain").is_dir() or (child / "presence").is_dir()):
                    roots.append(child)
        except OSError:
            pass
    return roots

def _parse_agy_iso_ms(raw):
    if not isinstance(raw, str):
        return 0.0
    m = _AGY_ISO_RE.match(raw.strip())
    if not m:
        return 0.0
    dp, tp, fp, tzp = m.groups()
    frac = f".{fp[:6].ljust(6, '0')}" if fp else ""
    tz = (tzp or "Z").strip()
    if tz == "Z":
        tz = "+00:00"
    try:
        dt = datetime.fromisoformat(f"{dp}T{tp}{frac}{tz}")
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp() * 1000.0
    except ValueError:
        return 0.0

def _uri_to_path(uri):
    if not isinstance(uri, str) or not uri.startswith("file:"):
        return ""
    try:
        raw_path = unquote(urlparse(uri).path or "")
        return str(Path(raw_path).expanduser().resolve()) if raw_path else ""
    except OSError:
        return ""

def _locate_agy_by_summaries_db(cwd, since_ms=0.0, excluded_ids=None):
    if not cwd or since_ms <= 0.0:
        return None
    try:
        resolved_cwd = str(Path(cwd).expanduser().resolve())
    except OSError:
        return None
    excl = {str(x).lower() for x in (excluded_ids or ()) if x}
    cutoff_ms = since_ms - 5000.0
    best_id, best_at = None, -1.0
    for root in _agy_roots():
        dbp = root / "conversation_summaries.db"
        if not dbp.is_file():
            continue
        con = None
        try:
            con = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=1.0)
            rows = con.execute(
                "SELECT conversation_id, workspace_uris, last_modified_time "
                "FROM conversation_summaries WHERE step_count > 0"
            ).fetchall()
        except Exception:
            continue
        finally:
            if con is not None:
                con.close()
        for cid, uris_raw, mod_raw in rows:
            if not isinstance(cid, str) or not _SESS_ID_RE.match(cid):
                continue
            cid_low = cid.lower()
            if cid_low in excl:
                continue
            at_ms = _parse_agy_iso_ms(mod_raw)
            if at_ms < cutoff_ms:
                continue
            try:
                uris = json.loads(uris_raw) if isinstance(uris_raw, str) else []
            except Exception:
                continue
            if isinstance(uris, list) and any(_uri_to_path(u) == resolved_cwd for u in uris if isinstance(u, str)):
                if at_ms > best_at:
                    best_id, best_at = cid_low, at_ms
    return best_id

def locate_transcript(agent, kind, value, cwd, pane_id="", since_ms=0.0, excluded_ids=None, has_cwd_rival=False):
    home = Path.home()
    if kind == "path" and value:
        p = Path(value).expanduser()
        return str(p) if p.is_file() else None
    if agent == "agy":
        conv_id = value.strip().lower() if value and _SESS_ID_RE.match(value) else ""
        if not conv_id:
            proc_hit, pane_seen = _scan_proc("agy", pane_id)
            if proc_hit:
                conv_id = proc_hit
            elif pane_seen:
                return None
        if not conv_id and cwd and not has_cwd_rival:
            conv_id = _locate_agy_by_summaries_db(cwd, since_ms=since_ms, excluded_ids=excluded_ids) or ""
        if not conv_id:
            return None
        for root in _agy_roots():
            p = root / "brain" / conv_id.lower() / ".system_generated" / "logs" / "transcript.jsonl"
            if p.is_file():
                return str(p)
        return None
    if agent == "codex":
        if not value:
            proc_hit, pane_seen = _scan_proc("codex", pane_id)
            if proc_hit and Path(proc_hit).is_file():
                return proc_hit
            if pane_seen or has_cwd_rival:
                return None
            if cwd:
                resolved_cwd = str(Path(cwd).expanduser().resolve())
                sess_root = Path(os.environ.get("CODEX_HOME") or (home / ".codex")) / "sessions"
                excl = {str(x).lower() for x in (excluded_ids or ()) if x}
                cutoff_s = (since_ms - 5000.0) / 1000.0 if since_ms > 0.0 else 0.0
                if sess_root.is_dir():
                    cands = []
                    for p in sess_root.rglob("rollout-*.jsonl"):
                        try:
                            mt = p.stat().st_mtime
                        except OSError:
                            continue
                        if cutoff_s > 0.0 and mt < cutoff_s:
                            continue
                        cands.append((mt, p))
                    cands.sort(key=lambda x: x[0], reverse=True)
                    for _, p in cands[:40]:
                        m_id = _CODEX_ROLLOUT_ID_RE.search(p.name)
                        if m_id and m_id.group(1).lower() in excl:
                            continue
                        try:
                            with p.open("rb") as fh:
                                obj = json.loads(fh.readline(32768).decode("utf-8", errors="replace"))
                            mc = (obj.get("payload") or {}).get("cwd") if isinstance(obj, dict) else None
                            if isinstance(mc, str) and str(Path(mc).expanduser().resolve()) == resolved_cwd:
                                return str(p)
                        except Exception:
                            continue
            return None
        sess_root = Path(os.environ.get("CODEX_HOME") or (home / ".codex")) / "sessions"
        best, best_m = None, -1.0
        if sess_root.is_dir():
            for p in sess_root.rglob("rollout-*.jsonl"):
                n = p.name
                if n.endswith(f"-{value}.jsonl") or f"-{value}_" in n or n.endswith(f"_{value}.jsonl"):
                    m = p.stat().st_mtime
                    if m > best_m:
                        best, best_m = str(p), m
        return best
    if not value:
        return None
    if agent == "claude":
        proj_root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (home / ".claude")) / "projects"
        if cwd:
            slug = "".join(c if c.isalnum() else "-" for c in cwd)
            cand = proj_root / slug / f"{value}.jsonl"
            if cand.is_file():
                return str(cand)
        if proj_root.is_dir():
            for d in proj_root.iterdir():
                cand = d / f"{value}.jsonl"
                if cand.is_file():
                    return str(cand)
    return None

def handle(req):
    op = req.get("op")
    p = req.get("params") or {}
    if op == "model_catalog":
        return probe_catalog(p.get("kind"))
    if op == "rpc":
        return rpc_once(p["method"], p.get("params"), float(p.get("timeout", 10.0)))
    if op == "ensure_server":
        return ensure_server()
    if op == "locate_transcript":
        return {
            "path": locate_transcript(
                p.get("agent", ""),
                p.get("kind", ""),
                p.get("value", ""),
                p.get("cwd", ""),
                p.get("pane_id", ""),
                since_ms=float(p.get("since_ms") or 0.0),
                excluded_ids=p.get("excluded_ids") or [],
                has_cwd_rival=bool(p.get("has_cwd_rival")),
            ),
            "home": str(Path.home()),
        }
    if op == "read_agy_full":
        t = Path(p["path"]).with_name("transcript_full.jsonl")
        want_steps = set(int(x) for x in (p.get("steps") or []))
        records = {}
        if t.is_file() and want_steps:
            try:
                for line in t.read_bytes().splitlines():
                    if not line.strip():
                        continue
                    obj = json.loads(line.decode("utf-8", errors="replace"))
                    if isinstance(obj, dict) and isinstance(obj.get("step_index"), int) and obj["step_index"] in want_steps:
                        records[str(obj["step_index"])] = obj
            except Exception:
                pass
        return {"records": records}
    if op == "read_slice":
        t = Path(p["path"])
        if not t.is_file():
            return {"exists": False, "size": 0, "offset": 0, "b64": ""}
        sz = t.stat().st_size
        start = min(max(0, int(p.get("offset", 0))), sz)
        lim = max(0, min(int(p.get("limit", 512*1024)), sz - start))
        with t.open("rb") as fh:
            fh.seek(start)
            chunk = fh.read(lim)
        nl = chunk.rfind(b"\n")
        if nl >= 0:
            chunk = chunk[: nl + 1]
        elif start + len(chunk) < sz and len(chunk) >= int(p.get("limit", 512*1024)):
            with t.open("rb") as fh:
                fh.seek(start + len(chunk))
                chunk = chunk + fh.readline(4 * 1024 * 1024)
        else:
            chunk = b""
        return {"exists": True, "size": sz, "offset": start + len(chunk), "b64": base64.b64encode(chunk).decode("ascii")}
    if op == "read_tail":
        t = Path(p["path"])
        if not t.is_file():
            return {"exists": False, "size": 0, "start_offset": 0, "end_offset": 0, "has_older": False, "b64": ""}
        sz = t.stat().st_size
        if sz == 0:
            return {"exists": True, "size": 0, "start_offset": 0, "end_offset": 0, "has_older": False, "b64": ""}
        before_off = int(p.get("before_offset", -1))
        max_b = max(16 * 1024, int(p.get("max_bytes", 512 * 1024)))
        end = sz if before_off < 0 or before_off > sz else before_off
        if end == 0:
            return {"exists": True, "size": sz, "start_offset": 0, "end_offset": 0, "has_older": False, "b64": ""}
        read_start = max(0, end - max_b)
        with t.open("rb") as fh:
            fh.seek(read_start)
            raw = fh.read(end - read_start)
        if before_off < 0:
            last_nl = raw.rfind(b"\n")
            if last_nl >= 0:
                end = read_start + last_nl + 1
                raw = raw[: last_nl + 1]
            else:
                return {"exists": True, "size": sz, "start_offset": 0, "end_offset": 0, "has_older": False, "b64": ""}
        start = read_start
        if start > 0:
            first_nl = raw.find(b"\n")
            if first_nl >= 0:
                start = read_start + first_nl + 1
                raw = raw[first_nl + 1 :]
            else:
                return {"exists": True, "size": sz, "start_offset": end, "end_offset": end, "has_older": True, "b64": ""}
        return {
            "exists": True,
            "size": sz,
            "start_offset": start,
            "end_offset": end,
            "has_older": start > 0,
            "b64": base64.b64encode(raw).decode("ascii"),
        }
    if op == "list_dirs":
        r = Path(p.get("path") or "~").expanduser().resolve()
        if not r.is_dir():
            raise RuntimeError(f"not_found:{r}")
        entries = []
        for c in sorted(r.iterdir(), key=lambda x: x.name.lower()):
            if c.name.startswith("."):
                continue
            try:
                if c.is_dir():
                    entries.append({"name": c.name, "path": str(c)})
            except OSError:
                continue
        return {"path": str(r), "home": str(Path.home()), "entries": entries}
    if op == "mkdir":
        raw_name = str(p.get("name") or "").strip()
        name = Path(raw_name).name
        if not name or name in {".", ".."} or "/" in raw_name or "\\" in raw_name:
            raise RuntimeError("bad_request:invalid directory name")
        target = Path(p.get("parent") or "~").expanduser().resolve() / name
        target.mkdir(parents=True, exist_ok=True)
        return {"path": str(target)}
    if op == "write_upload":
        name = Path(str(p.get("name") or "upload.bin")).name.strip()
        root_dir = Path.home() / ".cache" / "akashic-herdr-uploads"
        root_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(root_dir, 0o700)
        base = root_dir / secrets.token_hex(6)
        base.mkdir(mode=0o700, parents=True, exist_ok=False)
        dest = base / name
        dest.write_bytes(base64.b64decode(p["b64"]))
        os.chmod(dest, 0o600)
        return {"path": str(dest)}
    if op == "read_image":
        t = Path(p["path"]).expanduser().resolve()
        home = Path.home().resolve()
        if not (str(t).startswith(str(home) + os.sep) or str(t).startswith("/tmp/")):
            raise RuntimeError("forbidden:path outside home/tmp")
        if not t.is_file() or t.stat().st_size > 20 * 1024 * 1024:
            raise RuntimeError("not_found:image unavailable")
        raw_bytes = t.read_bytes()
        ok_magic = (
            raw_bytes.startswith(b"\x89PNG\r\n\x1a\n")
            or raw_bytes.startswith(b"\xff\xd8\xff")
            or raw_bytes.startswith((b"GIF87a", b"GIF89a"))
            or (len(raw_bytes) >= 12 and raw_bytes.startswith(b"RIFF") and raw_bytes[8:12] == b"WEBP")
            or raw_bytes.startswith(b"BM")
        )
        if not ok_magic:
            raise RuntimeError("forbidden:not a valid image file")
        return {"b64": base64.b64encode(raw_bytes).decode("ascii")}
    raise RuntimeError(f"bad_request:unknown op {op}")

def respond(req):
    rid = req.get("id")
    try:
        emit({"kind": "res", "id": rid, "result": handle(req)})
    except Exception as exc:
        text = str(exc)
        code, msg = text.split(":", 1) if ":" in text else ("error", text)
        emit({"kind": "res", "id": rid, "error": {"code": code, "message": msg}})

start_sub_thread()
emit({"kind": "hello", "home": str(Path.home())})
with ThreadPoolExecutor(max_workers=2) as catalog_pool:
    for raw in sys.stdin:
        if not raw.strip():
            continue
        req = json.loads(raw)
        if req.get("op") == "model_catalog":
            catalog_pool.submit(respond, req)
        else:
            respond(req)
'''


MAX_STREAM_CHUNK = 512 * 1024


class RemoteHerdrClient:
    """经 SSH 或 Host-Bridge stdio NDJSON 轻桥管理 Herdr 节点，接口与 LocalHerdrClient 保持对称。"""

    def __init__(
        self,
        machine: MachineConfig,
        *,
        host_streams: tuple[Any, Any] | None = None,
        local_on_host: bool = False,
    ) -> None:
        self.machine = machine
        self._host_streams = host_streams
        self._local_on_host = local_on_host
        self._proc: asyncio.subprocess.Process | None = None
        self._stream_id: str | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._disconnected = asyncio.Event()
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._callbacks: set[EventCallback] = set()
        self._lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self.remote_home: str = ""

    def _owner_key(self) -> str:
        return f"herdr:{self.machine.id}"

    def _disconnect_error(self) -> HerdrUnavailableError:
        label = self.machine.ssh_target or self.machine.label or self.machine.id
        return HerdrUnavailableError(f"Herdr 桥接已断开 ({label})")

    def _handle_line(self, raw: bytes) -> None:
        if not raw:
            return
        try:
            msg = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return
        if not isinstance(msg, dict):
            return
        kind = msg.get("kind")
        if kind == "hello":
            self.remote_home = str(msg.get("home") or "")
        elif kind == "res":
            fut = self._pending.pop(str(msg.get("id") or ""), None)
            if fut and not fut.done():
                if msg.get("error"):
                    err = msg["error"]
                    code = str(err.get("code") or "error")
                    message = str(err.get("message") or "error")
                    if code == "herdr_unavailable":
                        fut.set_exception(HerdrUnavailableError(message))
                    else:
                        fut.set_exception(HerdrError(code, message))
                else:
                    fut.set_result(dict(msg.get("result") or {}))
        elif kind == "event":
            payload = msg.get("payload")
            if isinstance(payload, dict):
                for cb in list(self._callbacks):
                    asyncio.create_task(cb(payload))

    def _fail_pending(self) -> None:
        err = self._disconnect_error()
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(err)
        self._pending.clear()

    def _build_argv(self) -> tuple[str, ...]:
        script_b64 = base64.b64encode(REMOTE_BRIDGE_SCRIPT.encode("utf-8")).decode("ascii")
        cfg_b64 = base64.b64encode(
            json.dumps(
                {
                    "event_kinds": list(EVENT_KINDS),
                    "pane_event_kinds": list(PANE_EVENT_KINDS),
                    "pane_topology_events": sorted(PANE_TOPOLOGY_EVENTS),
                    "session": self.machine.session or "default",
                    "socket_path": self.machine.socket_path or "",
                    "herdr_bin": self.machine.herdr_bin or "",
                }
            ).encode("utf-8")
        ).decode("ascii")
        if self._local_on_host:
            return (
                "python3",
                "-u",
                "-c",
                "import base64,sys; exec(base64.b64decode(sys.argv[1]))",
                script_b64,
                cfg_b64,
            )
        if not self.machine.ssh_target:
            raise HerdrUnavailableError(f"机器 {self.machine.id} 未配置 ssh_target")
        remote_cmd = (
            "python3 -u -c "
            "'import base64,sys; exec(base64.b64decode(sys.argv[1]))' "
            f"{script_b64} {cfg_b64}"
        )
        return (
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=8",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
            "--",
            self.machine.ssh_target,
            remote_cmd,
        )

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stderr is None:
            return
        try:
            while await proc.stderr.read(4096):
                pass
        except (asyncio.CancelledError, OSError):
            pass

    async def _drain_stderr_streams(self, ctx: Any, streams: Any, owner_key: str, identity: str) -> None:
        offset = 0
        try:
            while True:
                out = await streams.read(ctx, owner_key, identity=identity, stream="stderr", offset=offset)
                offset = out.next_offset
                if out.eof:
                    return
        except (asyncio.CancelledError, Exception):
            return

    async def _ensure_bridge(self) -> None:
        async with self._lock:
            if self._host_streams is not None:
                if self._stream_id is not None and not self._disconnected.is_set():
                    return
                argv = self._build_argv()
                ctx, streams = self._host_streams
                owner_key = self._owner_key()
                async with ctx.runtime_scope():
                    identity = await streams.open(ctx, owner_key, argv=argv, cwd="/", env={})
                self._disconnected = asyncio.Event()
                self._stream_id = identity
                # A task owned by this Fiber is cancelled before call draining.
                # An arbitrary entrypoint task would keep its lease until detach,
                # which runs only after the lease has already been released.
                self._reader_task = await ctx.spawn(
                    self._read_loop_streams(ctx, streams, owner_key, identity, self._disconnected),
                    name=f"herdr-bridge-stdout:{self.machine.id}",
                )
                self._stderr_task = await ctx.spawn(
                    self._drain_stderr_streams(ctx, streams, owner_key, identity),
                    name=f"herdr-bridge-stderr:{self.machine.id}",
                )
                return

            if self._proc and self._proc.returncode is None and not self._disconnected.is_set():
                return
            argv = self._build_argv()
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=MAX_LINE_BYTES,
            )
            self._disconnected = asyncio.Event()
            self._proc = proc
            self._reader_task = asyncio.create_task(self._read_loop(proc, self._disconnected))
            self._stderr_task = asyncio.create_task(self._drain_stderr(proc))

    async def _read_loop(self, proc: asyncio.subprocess.Process, disconnected: asyncio.Event) -> None:
        assert proc.stdout is not None
        try:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                self._handle_line(raw)
        finally:
            disconnected.set()
            if proc.returncode is None:
                proc.terminate()
            self._fail_pending()

    async def _read_loop_streams(
        self,
        ctx: Any,
        streams: Any,
        owner_key: str,
        identity: str,
        disconnected: asyncio.Event,
    ) -> None:
        offset = 0
        buf = bytearray()
        try:
            while True:
                out = await streams.read(ctx, owner_key, identity=identity, stream="stdout", offset=offset)
                offset = out.next_offset
                if out.data:
                    buf.extend(out.data)
                    while b"\n" in buf:
                        line, _, tail = buf.partition(b"\n")
                        buf = bytearray(tail)
                        self._handle_line(bytes(line))
                    if len(buf) > MAX_LINE_BYTES:
                        buf.clear()
                if out.eof:
                    if buf:
                        self._handle_line(bytes(buf))
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            disconnected.set()
            if self._stream_id == identity:
                self._stream_id = None
            try:
                await streams.close(ctx, owner_key, identity=identity)
            except Exception:
                pass
            self._fail_pending()

    async def _write_payload(self, data: bytes, timeout: float) -> None:
        async with self._write_lock:
            if self._host_streams is not None:
                identity = self._stream_id
                if not identity:
                    raise self._disconnect_error()
                ctx, streams = self._host_streams
                owner_key = self._owner_key()
                async with ctx.runtime_scope():
                    for start in range(0, len(data), MAX_STREAM_CHUNK):
                        chunk = data[start : start + MAX_STREAM_CHUNK]
                        await asyncio.wait_for(
                            streams.write(ctx, owner_key, identity=identity, data=chunk),
                            timeout=min(10.0, timeout),
                        )
                return
            proc = self._proc
            if not proc or proc.stdin is None:
                raise self._disconnect_error()
            proc.stdin.write(data)
            await asyncio.wait_for(proc.stdin.drain(), timeout=min(5.0, timeout))

    async def _request(self, op: str, params: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
        await self._ensure_bridge()
        rid = secrets.token_hex(6)
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        payload = (json.dumps({"id": rid, "op": op, "params": params}, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            await self._write_payload(payload, timeout)
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise HerdrTimeoutError(f"远端操作超时: {op}") from exc
        finally:
            self._pending.pop(rid, None)

    async def model_catalog(self, kind: str) -> dict[str, object]:
        return await self._request("model_catalog", {"kind": kind}, timeout=25.0)

    async def ensure_server(self) -> None:
        await self._request("ensure_server", {}, timeout=20.0)

    async def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        return await self._request("rpc", {"method": method, "params": params or {}, "timeout": timeout}, timeout=timeout + 5.0)

    async def snapshot(self) -> dict[str, Any]:
        res = await self.call("session.snapshot", {}, timeout=8.0)
        snap = res.get("snapshot")
        if not isinstance(snap, dict):
            raise HerdrUnavailableError("远端 herdr 返回空快照")
        return snap

    async def subscribe(self, on_event: EventCallback, stop: asyncio.Event) -> None:
        await self._ensure_bridge()
        disconnected = self._disconnected
        self._callbacks.add(on_event)
        try:
            stop_task = asyncio.create_task(stop.wait())
            disc_task = asyncio.create_task(disconnected.wait())
            done, pending = await asyncio.wait({stop_task, disc_task}, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            if disc_task in done and not stop.is_set():
                raise self._disconnect_error()
        finally:
            self._callbacks.discard(on_event)

    async def locate_transcript(
        self,
        agent: str,
        kind: str,
        value: str,
        cwd: str,
        pane_id: str = "",
        *,
        since_ms: float = 0.0,
        excluded_ids: set[str] | frozenset[str] | None = None,
        has_cwd_rival: bool = False,
    ) -> str | None:
        res = await self._request(
            "locate_transcript",
            {
                "agent": agent,
                "kind": kind,
                "value": value,
                "cwd": cwd,
                "pane_id": pane_id,
                "since_ms": since_ms,
                "excluded_ids": sorted(excluded_ids) if excluded_ids else [],
                "has_cwd_rival": has_cwd_rival,
            },
        )
        path = res.get("path")
        return str(path) if isinstance(path, str) and path else None

    async def read_agy_full_lines(self, path: str, steps: list[int]) -> dict[int, dict[str, Any]]:
        if not steps:
            return {}
        res = await self._request("read_agy_full", {"path": path, "steps": steps}, timeout=15.0)
        raw_recs = res.get("records")
        if not isinstance(raw_recs, dict):
            return {}
        return {int(k): v for k, v in raw_recs.items() if str(k).isdigit() and isinstance(v, dict)}

    async def read_file_slice(self, path: str, offset: int = 0, limit: int = 512 * 1024) -> dict[str, Any]:
        res = await self._request("read_slice", {"path": path, "offset": offset, "limit": limit})
        raw = base64.b64decode(res.get("b64") or "")
        return {"exists": bool(res.get("exists")), "size": int(res.get("size") or 0), "offset": int(res.get("offset") or 0), "data": raw}

    async def read_file_tail(self, path: str, before_offset: int = -1, max_bytes: int = 512 * 1024) -> dict[str, Any]:
        res = await self._request("read_tail", {"path": path, "before_offset": before_offset, "max_bytes": max_bytes}, timeout=20.0)
        raw = base64.b64decode(res.get("b64") or "")
        return {
            "exists": bool(res.get("exists")),
            "size": int(res.get("size") or 0),
            "start_offset": int(res.get("start_offset") or 0),
            "end_offset": int(res.get("end_offset") or 0),
            "has_older": bool(res.get("has_older")),
            "data": raw,
        }

    async def list_dirs(self, base_path: str = "") -> dict[str, Any]:
        return await self._request("list_dirs", {"path": base_path})

    async def mkdir(self, parent: str, name: str) -> dict[str, Any]:
        return await self._request("mkdir", {"parent": parent, "name": name})

    async def write_upload(self, _upload_root: Path, filename: str, data: bytes) -> str:
        res = await self._request("write_upload", {"name": filename, "b64": base64.b64encode(data).decode("ascii")}, timeout=30.0)
        return str(res["path"])

    async def read_image(self, path: str) -> bytes:
        res = await self._request("read_image", {"path": path}, timeout=20.0)
        return base64.b64decode(res.get("b64") or "")

    async def close(self) -> None:
        self._disconnected.set()
        for task in (self._reader_task, self._stderr_task):
            if task:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._reader_task = None
        self._stderr_task = None
        if self._stream_id and self._host_streams is not None:
            identity = self._stream_id
            self._stream_id = None
            ctx, streams = self._host_streams
            try:
                async with ctx.runtime_scope():
                    await streams.close(ctx, self._owner_key(), identity=identity)
            except Exception:
                pass
        if self._proc and self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                self._proc.kill()
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
        self._proc = None

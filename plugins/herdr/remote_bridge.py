"""远端机器 SSH 单文件轻桥客户端：一条 stdio NDJSON 管道复用 RPC、事件流、Transcript 增量读与图片上传。"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import secrets
import shlex
import zlib
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

from .model_catalog import PROBE_SOURCE
from .protocol import (
    EVENT_KINDS,
    MAX_LINE_BYTES,
    PANE_EVENT_KINDS,
    PANE_TOPOLOGY_EVENTS,
    HerdrError,
    HerdrTimeoutError,
    HerdrUnavailableError,
    MachineConfig,
)

logger = logging.getLogger(__name__)

EventCallback = Callable[[dict[str, Any]], Coroutine[Any, Any, None]]
ReverseHandler = Callable[[str, dict[str, Any]], Coroutine[Any, Any, dict[str, Any]]]

REMOTE_BRIDGE_SCRIPT = Path(__file__).with_name("foreground.py").read_text(encoding="utf-8") + PROBE_SOURCE + r'''
import base64, json, mimetypes, os, re, secrets, shutil, socket, sqlite3, stat, subprocess, sys, threading, time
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
MCP_BRIDGE_SOCK = _CFG.get("mcp_socket_path") or ""
OUT_LOCK = threading.Lock()
_REV_LOCK = threading.Lock()
_REV_PENDING = {}
_MCP_CONN_SEM = threading.BoundedSemaphore(16)

def _mcp_sock_path():
    if MCP_BRIDGE_SOCK:
        return Path(MCP_BRIDGE_SOCK).expanduser()
    return Path.home() / ".cache" / "akashic-herdr" / "bridge.sock"

def _reverse_call(op, params, timeout=125.0):
    rid = secrets.token_hex(8)
    ev = threading.Event()
    slot = [None]
    with _REV_LOCK:
        _REV_PENDING[rid] = (ev, slot)
    try:
        emit({"kind": "reverse_req", "id": rid, "op": op, "params": params or {}})
        ok = ev.wait(timeout)
    finally:
        with _REV_LOCK:
            _REV_PENDING.pop(rid, None)
    if not ok or slot[0] is None:
        return {"error": {"code": "timeout", "message": f"Akashic 反向调用超时: {op}"}}
    return slot[0]

def _serve_mcp_conn(conn):
    try:
        conn.settimeout(130.0)
        buf = bytearray()
        while True:
            ch = conn.recv(65536)
            if not ch:
                break
            buf.extend(ch)
            if b"\n" in ch or len(buf) > 16 * 1024 * 1024:
                break
        line = bytes(buf).split(b"\n", 1)[0]
        if not line:
            return
        req = json.loads(line.decode("utf-8", errors="replace"))
        op = str(req.get("op") or "")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        reply = _reverse_call(op, params, timeout=125.0)
        conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
    except Exception as exc:
        try:
            conn.sendall((json.dumps({"error": {"code": "error", "message": str(exc)}}, ensure_ascii=False) + "\n").encode("utf-8"))
        except Exception:
            pass
    finally:
        _MCP_CONN_SEM.release()
        try:
            conn.close()
        except Exception:
            pass

def start_mcp_socket_server():
    def _loop():
        sp = _mcp_sock_path()
        try:
            sp.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(sp.parent, 0o700)
            if sp.exists() or sp.is_symlink():
                st = os.lstat(sp)
                if not stat.S_ISSOCK(st.st_mode):
                    return
                sp.unlink()
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sp))
            os.chmod(sp, 0o600)
            srv.listen(32)
            while True:
                conn, _ = srv.accept()
                if not _MCP_CONN_SEM.acquire(blocking=False):
                    try:
                        conn.sendall(b'{"error":{"code":"busy","message":"MCP bridge busy"}}\n')
                    except Exception:
                        pass
                    try:
                        conn.close()
                    except Exception:
                        pass
                    continue
                threading.Thread(target=_serve_mcp_conn, args=(conn,), daemon=True).start()
        except Exception:
            return
    threading.Thread(target=_loop, daemon=True).start()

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
    for pane in (snap or {}).get("panes") or []:
        if isinstance(pane, dict):
            add(pane.get("pane_id"))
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

def _extract_topology_ids(snap):
    pane_ids = set(_extract_pane_ids(snap))
    ws_ids = set()
    tab_ids = set()
    for ws in (snap or {}).get("workspaces") or []:
        if isinstance(ws, dict):
            wid = ws.get("workspace_id")
            if isinstance(wid, str) and wid.strip():
                ws_ids.add(wid.strip())
            for tab in ws.get("tabs") or []:
                if isinstance(tab, dict):
                    tid = tab.get("tab_id")
                    if isinstance(tid, str) and tid.strip():
                        tab_ids.add(tid.strip())
    for tab in (snap or {}).get("tabs") or []:
        if isinstance(tab, dict):
            tid = tab.get("tab_id")
            if isinstance(tid, str) and tid.strip():
                tab_ids.add(tid.strip())
    return pane_ids, ws_ids, tab_ids

def _is_topology_candidate(ev, sub_panes, sub_ws, sub_tabs):
    name = ev.get("event")
    if not isinstance(name, str) or name not in PANE_TOPOLOGY_EVENTS:
        return False
    kind = name.replace(".", "_")
    data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
    pane_obj = data.get("pane") if isinstance(data.get("pane"), dict) else {}
    ws_obj = data.get("workspace") if isinstance(data.get("workspace"), dict) else {}
    tab_obj = data.get("tab") if isinstance(data.get("tab"), dict) else {}
    pid = str(data.get("pane_id") or pane_obj.get("pane_id") or "").strip()
    wid = str(data.get("workspace_id") or ws_obj.get("workspace_id") or "").strip()
    tid = str(data.get("tab_id") or tab_obj.get("tab_id") or "").strip()
    if kind in ("pane_created", "pane_agent_detected"):
        return not (pid and pid in sub_panes)
    if kind in ("pane_closed", "pane_exited"):
        return not (pid and pid not in sub_panes)
    if kind == "workspace_closed":
        return not (wid and wid not in sub_ws)
    if kind == "tab_closed":
        return not (tid and tid not in sub_tabs)
    return True

def start_sub_thread():
    def loop():
        include_panes = True
        while True:
            s = fh = None
            try:
                sp = sock_path()
                if not sp.exists():
                    time.sleep(1.5)
                    continue
                pane_ids = []
                sub_panes = set()
                sub_ws = set()
                sub_tabs = set()
                if include_panes and PANE_EVENT_KINDS:
                    try:
                        raw_snap = (rpc_once("session.snapshot", {}, 5.0) or {}).get("snapshot")
                        pane_ids = _extract_pane_ids(raw_snap)
                        sub_panes, sub_ws, sub_tabs = _extract_topology_ids(raw_snap)
                    except Exception:
                        include_panes = False
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(5)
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
                retry = None if include_panes else time.monotonic() + 5
                include_panes = True
                s.settimeout(None if retry is None else 5)
                emit({"kind": "ready"})
                while True:
                    try:
                        raw = fh.readline()
                    except socket.timeout:
                        if retry is not None:
                            break
                        raise
                    if not raw or (retry is not None and time.monotonic() >= retry):
                        break
                    try:
                        ev = json.loads(raw.decode("utf-8", errors="replace"))
                    except Exception:
                        continue
                    if isinstance(ev, dict) and isinstance(ev.get("event"), str):
                        emit({"kind": "event", "payload": ev})
                        if _is_topology_candidate(ev, sub_panes, sub_ws, sub_tabs):
                            try:
                                next_snap = (rpc_once("session.snapshot", {}, 5.0) or {}).get("snapshot")
                            except Exception:
                                break
                            next_panes, next_ws, next_tabs = _extract_topology_ids(next_snap)
                            if next_panes != sub_panes:
                                break
                            sub_ws = next_ws
                            sub_tabs = next_tabs
            except Exception as exc:
                emit({"kind": "sub_error", "message": str(exc)})
                time.sleep(1.5)
            finally:
                if fh is not None:
                    fh.close()
                if s is not None:
                    s.close()
    t = threading.Thread(target=loop, daemon=True)
    t.start()

_SESS_ID_RE = re.compile(r"^[0-9a-fA-F-]{6,80}$")
_AGY_ISO_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$")
_CODEX_ROLLOUT_ID_RE = re.compile(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})(?=\.jsonl$)")

def _pane_matches_env(want, env_raw):
    entries = env_raw.split(b"\x00")
    if SESSION and not want.startswith("hc:"):
        session = next((v[14:] for v in entries if v.startswith(b"HERDR_SESSION=")), b"default")
        if session != SESSION.encode():
            return False
    for item in entries:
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

_TERM_SPINNER_RE = re.compile(r"^[\s\u2800-\u28ff⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏◐◓◑◒●○◉◎•·∙◆◇▸▹▶▷■□▪▫★☆✦✧⚡⚙⏳⌛✓✔✕✖✗✘⚠]+")
_SHELL_TITLE_RE = re.compile(r"^(?:[a-zA-Z0-9_.-]+@[a-zA-Z0-9_.-]+[: ].*|~/.*|/.*)$")
_GENERIC_TITLES = frozenset({"bash", "zsh", "sh", "fish", "tmux", "codex", "claude", "agy", "opencode", "node", "python", "python3"})

def _clean_term_title(raw):
    s = _TERM_SPINNER_RE.sub("", (raw or "").strip()).strip()
    if not s or _SHELL_TITLE_RE.match(s) or s.lower() in _GENERIC_TITLES:
        return ""
    if " | " in s:
        left = s.split(" | ", 1)[0].strip()
        if left:
            s = left
    if s.lower() in _GENERIC_TITLES or s.isdigit():
        return ""
    return s

def _locate_codex_by_title(cleaned_title, cwd="", excluded_ids=None):
    if not cleaned_title:
        return None
    excl = {str(x).lower() for x in (excluded_ids or ()) if x}
    key = cleaned_title.lower()
    id_by_name, _ = _codex_idx_maps()
    matched_id = id_by_name.get(key)
    if matched_id and matched_id.lower() not in excl:
        hit = locate_transcript("codex", "id", matched_id, cwd)
        if hit:
            return hit
    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    resolved_cwd = str(Path(cwd).expanduser().resolve()) if cwd else ""
    try:
        dbs = sorted(codex_home.glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        dbs = []
    for dbp in dbs:
        con = None
        try:
            con = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=1.0)
            rows = con.execute(
                "SELECT id, rollout_path, cwd FROM threads WHERE lower(name) = ? ORDER BY updated_at DESC LIMIT 8",
                (key,),
            ).fetchall()
        except Exception:
            continue
        finally:
            if con is not None:
                con.close()
        fallback_hit = None
        for tid, rpath, rcwd in rows:
            if not isinstance(tid, str) or tid.lower() in excl:
                continue
            cand = None
            if isinstance(rpath, str) and rpath and Path(rpath).is_file():
                cand = rpath
            else:
                cand = locate_transcript("codex", "id", tid, cwd)
            if not cand:
                continue
            if resolved_cwd and isinstance(rcwd, str) and rcwd:
                try:
                    if str(Path(rcwd).expanduser().resolve()) == resolved_cwd:
                        return cand
                except OSError:
                    pass
            if fallback_hit is None:
                fallback_hit = cand
        if fallback_hit:
            return fallback_hit
    return None

def locate_transcript(agent, kind, value, cwd, pane_id="", terminal_title="", since_ms=0.0, excluded_ids=None, has_cwd_rival=False):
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
            if pane_seen and has_cwd_rival:
                return None
            cleaned_tt = _clean_term_title(terminal_title)
            if cleaned_tt:
                title_hit = _locate_codex_by_title(cleaned_tt, cwd=cwd, excluded_ids=excluded_ids)
                if title_hit:
                    return title_hit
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

_META_XML_NOISE_RE = re.compile(
    r"<(?:command-name|command-message|command-args|local-command-[a-z-]+|system-reminder|environment_context|permissions|collaboration_mode|INSTRUCTIONS)[^>]*>.*?</(?:command-name|command-message|command-args|local-command-[a-z-]+|system-reminder|environment_context|permissions|collaboration_mode|INSTRUCTIONS)>",
    re.DOTALL | re.IGNORECASE,
)
_META_IMG_RE = re.compile(r"\[Image #\d+\]", re.IGNORECASE)
_META_AGY_MODEL_RE = re.compile(r"Model\s+changed\s+to\s+([^\n.]+)", re.IGNORECASE)
_META_CODEX_SYS_PFX = ("# AGENTS.md", "<environment_context>", "<permissions", "<collaboration_mode>", "<INSTRUCTIONS>", "<turn_aborted>")
_AGY_DB_TITLE_CACHE = {}
_AGY_JSON_TITLE_CACHE = {}
_CODEX_IDX_CACHE = {}
_REMOTE_FILE_META_CACHE = {}

def _clean_meta_title(raw, max_len=56):
    if not isinstance(raw, str) or not raw.strip():
        return ""
    cmd_args_m = re.search(r"<command-args>\s*(.*?)\s*</command-args>", raw, re.DOTALL | re.IGNORECASE)
    s = _META_XML_NOISE_RE.sub(" ", raw)
    s = re.sub(r"<pasted_content[^>]*>.*?</pasted_content>", " ", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"</?(?:USER_REQUEST|ADDITIONAL_METADATA|user_action)[^>]*>", " ", s, flags=re.IGNORECASE)
    s = _META_IMG_RE.sub(" ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"^\s*(?:[•·●▪▸\-*]+)\s+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    if (not s or len(s) <= 1 or s.startswith(("/", "$"))) and cmd_args_m:
        s = re.sub(r"<[^>]+>", " ", cmd_args_m.group(1))
        s = re.sub(r"\s+", " ", s).strip()
    if not s or len(s) <= 1 or s.startswith(("/", "$")) or s.startswith("[Request interrupted by user"):
        return ""
    return (s[: max_len - 1].rstrip() + "…") if len(s) > max_len else s

def _agy_db_titles(dbp):
    try:
        st = dbp.stat()
    except OSError:
        return {}
    k = str(dbp)
    c = _AGY_DB_TITLE_CACHE.get(k)
    if c and c[0] == st.st_mtime_ns and c[1] == st.st_size:
        return c[2]
    m = {}
    con = None
    try:
        con = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=1.0)
        for cid, rt, rp, mod_raw in con.execute(
            "SELECT conversation_id, title, preview, last_modified_time FROM conversation_summaries"
        ).fetchall():
            if not isinstance(cid, str) or not cid.strip():
                continue
            t = _clean_meta_title(str(rt or "")) or _clean_meta_title(str(rp or ""))
            mod_ms = int(_parse_agy_iso_ms(mod_raw)) if mod_raw else 0
            if t or mod_ms:
                m[cid.strip().lower()] = (t, mod_ms)
    except Exception:
        return c[2] if c else {}
    finally:
        if con is not None:
            con.close()
    _AGY_DB_TITLE_CACHE[k] = (st.st_mtime_ns, st.st_size, m)
    return m

def _agy_json_titles(mp):
    try:
        st = mp.stat()
    except OSError:
        return {}
    k = str(mp)
    c = _AGY_JSON_TITLE_CACHE.get(k)
    if c and c[0] == st.st_mtime_ns and c[1] == st.st_size:
        return c[2]
    m = {}
    try:
        raw = json.loads(mp.read_text(encoding="utf-8", errors="replace"))
        convs = raw.get("conversations") if isinstance(raw, dict) else None
        if isinstance(convs, dict):
            for cid, entry in convs.items():
                if not isinstance(cid, str) or not isinstance(entry, dict):
                    continue
                sm = entry.get("summary")
                if not isinstance(sm, dict):
                    continue
                t = _clean_meta_title(str(sm.get("Title") or "")) or _clean_meta_title(str(sm.get("Preview") or ""))
                if t:
                    m[cid.strip().lower()] = t
    except Exception:
        return c[2] if c else {}
    _AGY_JSON_TITLE_CACHE[k] = (st.st_mtime_ns, st.st_size, m)
    return m

def _lookup_agy_native(conv_id, pref_root=None):
    cid = (conv_id or "").strip().lower()
    if not cid or not _SESS_ID_RE.match(cid):
        return "", 0
    roots = [pref_root] if pref_root else _agy_roots()
    best_mod = 0
    for root in roots:
        hit = _agy_db_titles(root / "conversation_summaries.db").get(cid)
        if hit:
            if hit[1] > best_mod:
                best_mod = hit[1]
            if hit[0]:
                return hit[0], hit[1]
    for root in roots:
        t = _agy_json_titles(root / "cache" / "conversation_metadata.json").get(cid, "")
        if t:
            return t, best_mod
    return "", best_mod

def _codex_idx_maps():
    idx = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")) / "session_index.jsonl"
    try:
        st = idx.stat()
    except OSError:
        return {}, {}
    k = str(idx)
    c = _CODEX_IDX_CACHE.get(k)
    if c and c[0] == st.st_mtime_ns and c[1] == st.st_size:
        return c[2], c[3]
    id_by_name = {}
    name_by_id = {}
    try:
        for ln in idx.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.startswith("{"):
                continue
            try:
                obj = json.loads(ln)
            except Exception:
                continue
            sid = obj.get("id")
            tn = obj.get("thread_name")
            if isinstance(sid, str) and isinstance(tn, str) and tn.strip():
                sid_s = sid.strip()
                tn_raw = tn.strip()
                id_by_name[tn_raw.lower()] = sid_s
                t = _clean_meta_title(tn_raw)
                if t:
                    name_by_id[sid_s] = t
    except Exception:
        return (c[2], c[3]) if c else ({}, {})
    _CODEX_IDX_CACHE[k] = (st.st_mtime_ns, st.st_size, id_by_name, name_by_id)
    return id_by_name, name_by_id

def _codex_idx_titles():
    return _codex_idx_maps()[1]

def _extract_file_meta(agent, path_str):
    tp = Path(path_str)
    try:
        st = tp.stat()
    except OSError:
        return {}
    ck = (path_str, st.st_mtime_ns, st.st_size)
    cached = _REMOTE_FILE_META_CACHE.get(ck)
    if cached is not None:
        return dict(cached)
    a = agent.lower()
    title, model, effort, speed, permission = "", "", "", "", ""
    try:
        with tp.open("rb") as f:
            head = f.read(128 * 1024)
            tail = b""
            if st.st_size > 128 * 1024:
                f.seek(max(0, st.st_size - 32 * 1024))
                tail = f.read(32 * 1024)
    except OSError:
        return {}
    head_lines = head.decode("utf-8", errors="replace").splitlines()
    tail_lines = tail.decode("utf-8", errors="replace").splitlines()[1:] if tail else []
    if a == "agy":
        first_user = ""
        for ln in head_lines + tail_lines:
            if not ln.startswith("{"):
                continue
            try:
                rec = json.loads(ln)
            except Exception:
                continue
            rt = str(rec.get("type") or "")
            if rt in {"user", "USER_INPUT"} and not first_user:
                raw_t = str(rec.get("content") or rec.get("text") or "")
                m = re.search(r"<USER_REQUEST>\s*(.*?)(?:</USER_REQUEST>|$)", raw_t, re.DOTALL)
                first_user = _clean_meta_title(m.group(1) if m else raw_t)
            elif rt == "SYSTEM_MESSAGE":
                mm = _META_AGY_MODEL_RE.search(str(rec.get("content") or ""))
                if mm:
                    model = mm.group(1).strip()
            elif rt in {"model", "assistant", "response", "turn_end", "meta", "PLANNER_RESPONSE"}:
                lbl = rec.get("modelLabel") or rec.get("model_label") or rec.get("model")
                if isinstance(lbl, str) and lbl.strip():
                    model = lbl.strip()
        title = first_user
    elif a == "codex":
        idx_t = ""
        m_id = _CODEX_ROLLOUT_ID_RE.search(tp.name)
        if m_id:
            idx_t = _codex_idx_titles().get(m_id.group(1), "")
        first_user = ""
        for ln in head_lines + tail_lines:
            if not ln.startswith("{"):
                continue
            try:
                rec = json.loads(ln)
            except Exception:
                continue
            rt = rec.get("type")
            pl = rec.get("payload")
            if not isinstance(pl, dict):
                continue
            if rt == "turn_context" or (rt == "event_msg" and pl.get("type") == "thread_settings_applied"):
                cfg = pl["thread_settings"] if isinstance(pl.get("thread_settings"), dict) else pl
                if isinstance(cfg.get("model"), str) and cfg["model"].strip():
                    model = cfg["model"].strip()
                value = cfg.get("effort") or cfg.get("reasoning_effort")
                if isinstance(value, str) and value.strip():
                    effort = value.strip()
                tier = cfg.get("service_tier")
                if tier in ("priority", "fast", "default", "ultrafast"):
                    speed = "fast" if tier == "priority" else tier
            elif rt == "event_msg" and pl.get("type") == "user_message" and not first_user:
                if isinstance(pl.get("message"), str):
                    first_user = _clean_meta_title(pl["message"])
            elif rt == "response_item" and pl.get("type") == "message" and pl.get("role") == "user" and not first_user:
                parts = pl.get("content")
                if isinstance(parts, list):
                    raw_t = " ".join(str(x.get("text") or "") for x in parts if isinstance(x, dict) and x.get("type") in {"input_text", "text"})
                    if not raw_t.lstrip().startswith(_META_CODEX_SYS_PFX):
                        first_user = _clean_meta_title(raw_t)
        title = idx_t or first_user
    elif a == "claude":
        custom, summary, first_user = "", "", ""
        for ln in head_lines + tail_lines:
            if not ln.startswith("{"):
                continue
            try:
                rec = json.loads(ln)
            except Exception:
                continue
            rt = rec.get("type")
            if rt == "custom-title" and isinstance(rec.get("customTitle"), str):
                custom = rec["customTitle"].strip()
            elif rt == "summary" and isinstance(rec.get("summary"), str) and not summary:
                summary = rec["summary"].strip()
            elif rt == "assistant":
                msg = rec.get("message")
                if isinstance(msg, dict) and isinstance(msg.get("model"), str) and msg["model"].strip():
                    model = msg["model"].strip()
            elif rt == "user" and not rec.get("isMeta") and not rec.get("isSidechain") and not first_user:
                msg = rec.get("message")
                cnt = msg.get("content") if isinstance(msg, dict) else None
                txt = ""
                if isinstance(cnt, str):
                    txt = cnt
                elif isinstance(cnt, list) and not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in cnt):
                    txt = " ".join(str(b.get("text") or "") for b in cnt if isinstance(b, dict) and b.get("type") == "text")
                first_user = _clean_meta_title(txt)
        title = _clean_meta_title(custom) or _clean_meta_title(summary) or first_user
    res = {k: v for k, v in (("title", title), ("model", model), ("effort", effort), ("speed", speed), ("permission", permission)) if v}
    res["last_active_ms"] = int(st.st_mtime * 1000)
    if len(_REMOTE_FILE_META_CACHE) > 2048:
        _REMOTE_FILE_META_CACHE.clear()
    _REMOTE_FILE_META_CACHE[ck] = res
    return dict(res)

def _extract_agy_id_root(path_str):
    parts = Path(path_str).parts
    for i in range(len(parts) - 1, 0, -1):
        if parts[i - 1] == "brain" and _SESS_ID_RE.match(parts[i]):
            return parts[i].lower(), (Path(*parts[: i - 1]) if i - 1 > 0 else None)
    return "", None

def _collect_session_metas(items):
    out = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("pane_id") or "")
        ag = str(item.get("agent") or "").lower()
        if not pid or not ag:
            continue
        kind = str(item.get("kind") or "")
        val = str(item.get("value") or "")
        cwd = str(item.get("cwd") or "")
        path_str = locate_transcript(
            ag,
            kind,
            val,
            cwd,
            pid,
            terminal_title=str(item.get("terminal_title") or ""),
            since_ms=float(item.get("since_ms") or 0.0),
            excluded_ids=item.get("excluded_ids") or [],
            has_cwd_rival=bool(item.get("has_cwd_rival")),
        )
        meta = _extract_file_meta(ag, path_str) if path_str else {}
        if ag == "agy":
            conv_id = ""
            pref_root = None
            if path_str:
                conv_id, pref_root = _extract_agy_id_root(path_str)
            if not conv_id and val and _SESS_ID_RE.match(val.strip()):
                conv_id = val.strip().lower()
            if conv_id:
                native_t, mod_ms = _lookup_agy_native(conv_id, pref_root)
                if native_t:
                    meta["title"] = native_t
                if mod_ms and mod_ms > int(meta.get("last_active_ms") or 0):
                    meta["last_active_ms"] = mod_ms
        if meta:
            out[pid] = meta
    return out

def handle(req):
    op = req.get("op")
    p = req.get("params") or {}
    if op == "file_stat":
        try:
            info = Path(p["path"]).stat()
        except FileNotFoundError:
            return {}
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("需要普通文件")
        return {"mtime_ms": info.st_mtime_ns // 1000000}
    if op == "model_catalog":
        return probe_catalog(p.get("kind"))
    if op == "rpc":
        return rpc_once(p["method"], p.get("params"), float(p.get("timeout", 10.0)))
    if op == "ensure_server":
        return ensure_server()
    if op == "foreground_profile":
        reply = rpc_once("pane.process_info", {"pane_id": p["pane_id"]}, timeout=4.0)
        return foreground_profile(p["agent"], reply["process_info"])
    if op == "session_metas":
        return {"metas": _collect_session_metas(p.get("items") or [])}
    if op == "locate_transcript":
        return {
            "path": locate_transcript(
                p.get("agent", ""),
                p.get("kind", ""),
                p.get("value", ""),
                p.get("cwd", ""),
                p.get("pane_id", ""),
                terminal_title=p.get("terminal_title", ""),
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
        try:
            with t.open("rb") as stream:
                for line in stream:
                    if not line.endswith(b"\n"):
                        break
                    head = re.match(rb'^\s*\{\s*"step_index"\s*:\s*(\d+)\b', line)
                    if head and int(head[1]) not in want_steps:
                        continue
                    try:
                        obj = json.loads(line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, dict) and type(obj.get("step_index")) is int and obj["step_index"] in want_steps:
                        records[str(obj["step_index"])] = obj
        except FileNotFoundError:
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
    if op == "list_files":
        root = Path(p.get("cwd") or "~").expanduser().resolve()
        if not root.is_dir():
            return {"files": []}
        needle = str(p.get("query") or "").strip().lower()
        lim = max(1, min(200, int(p.get("limit", 50))))
        skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".next", ".mypy_cache", ".pytest_cache", "target"}
        results = []
        visited = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs and not d.startswith("."))
            rel_dir = Path(dirpath).relative_to(root)
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                visited += 1
                if visited > 4000:
                    return {"files": results}
                rel = str(rel_dir / fname) if str(rel_dir) != "." else fname
                if needle and needle not in rel.lower():
                    continue
                results.append({"path": rel, "name": fname})
                if len(results) >= lim:
                    return {"files": results}
        return {"files": results}
    if op in {"browse_workspace", "read_workspace_file", "read_workspace_binary", "git_status", "git_diff"}:
        _SAFE_IMG_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico", ".avif"}
        _MD_EXTS = {".md", ".markdown", ".mdx"}
        _STRIP_GIT_ENV = (
            "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_PREFIX",
            "GIT_SUPER_PREFIX", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
        )
        def _git_env():
            e = {k: v for k, v in os.environ.items() if k not in _STRIP_GIT_ENV}
            e["GIT_TERMINAL_PROMPT"] = "0"
            e["GIT_OPTIONAL_LOCKS"] = "0"
            e["GIT_CONFIG_NOSYSTEM"] = "1"
            e["LC_ALL"] = "C"
            return e
        def _sniff_img(ext, head):
            if ext == ".png" and head.startswith(b"\x89PNG\r\n\x1a\n"):
                return "image/png"
            if ext in {".jpg", ".jpeg"} and head.startswith(b"\xff\xd8\xff"):
                return "image/jpeg"
            if ext == ".gif" and head.startswith((b"GIF87a", b"GIF89a")):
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
        def _val_parts(rp):
            if "\x00" in rp:
                raise RuntimeError("bad_request:invalid NUL byte in path")
            if rp.startswith("/"):
                raise RuntimeError("forbidden:path outside workspace")
            ps = [seg for seg in rp.split("/") if seg and seg != "."]
            if any(seg == ".." for seg in ps):
                raise RuntimeError("forbidden:path outside workspace")
            return ps
        def _resolve_under(rt, rp):
            ps = _val_parts(rp)
            if not ps:
                return rt
            cand = rt.joinpath(*ps).resolve()
            if cand != rt and rt not in cand.parents:
                raise RuntimeError("forbidden:path outside workspace")
            return cand
        def _open_reg(rt, rp):
            ps = _val_parts(rp)
            if not ps:
                raise RuntimeError("bad_request:missing rel_path")
            dfl = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
            ffl = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            cfd = os.open(str(rt), dfl)
            try:
                for seg in ps[:-1]:
                    try:
                        nfd = os.open(seg, dfl, dir_fd=cfd)
                    except OSError as exc:
                        raise RuntimeError(("forbidden:" if exc.errno == 40 else "not_found:") + seg) from exc
                    os.close(cfd)
                    cfd = nfd
                try:
                    fd = os.open(ps[-1], ffl, dir_fd=cfd)
                except OSError as exc:
                    if exc.errno == 40:
                        res_p = _resolve_under(rt, "/".join(ps))
                        if not res_p.is_file():
                            raise RuntimeError(f"not_found:{rp}") from exc
                        fd = os.open(str(res_p), os.O_RDONLY)
                    else:
                        raise RuntimeError(f"not_found:{rp}") from exc
                st_r = os.fstat(fd)
                if not stat.S_ISREG(st_r.st_mode):
                    os.close(fd)
                    raise RuntimeError(f"bad_request:not a regular file {rp}")
                return fd, st_r, "/".join(ps)
            finally:
                os.close(cfd)
        def _git_bytes(args, cwd_p, timeout=10.0, max_out=2 * 1024 * 1024):
            cmd = [
                "git", "--no-optional-locks", "-c", "core.fsmonitor=false",
                "-c", "core.quotePath=false", "-c", "diff.external=", "-c", "diff.mnemonicPrefix=false",
                *args,
            ]
            proc = subprocess.Popen(cmd, cwd=str(cwd_p), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_git_env())
            chunks = []
            err_holder = [b""]
            tot = 0
            trunc = False
            timed_out = [False]
            def _kill_on_timeout():
                timed_out[0] = True
                try:
                    proc.kill()
                except Exception:
                    pass
            def _drain_err():
                try:
                    err_holder[0] = proc.stderr.read(65536)
                except Exception:
                    pass
            timer = threading.Timer(timeout, _kill_on_timeout)
            err_t = threading.Thread(target=_drain_err, daemon=True)
            timer.start()
            err_t.start()
            try:
                while True:
                    chunk = proc.stdout.read(65536)
                    if not chunk:
                        break
                    if tot + len(chunk) > max_out:
                        rem = max(0, max_out - tot)
                        if rem:
                            chunks.append(chunk[:rem])
                            tot += rem
                        trunc = True
                        proc.kill()
                        break
                    chunks.append(chunk)
                    tot += len(chunk)
                rc = proc.wait(timeout=2.0)
                err_t.join(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
                return 124, b"".join(chunks), b"git error", True
            finally:
                timer.cancel()
            if timed_out[0]:
                return 124, b"".join(chunks), b"git timeout", True
            return rc, b"".join(chunks), err_holder[0], trunc
        def _git_scope(rt):
            rc, out, _, _ = _git_bytes(["rev-parse", "--show-toplevel"], rt, timeout=5.0, max_out=16384)
            if rc != 0 or not out.strip():
                return None
            tl = Path(out.decode("utf-8", errors="replace").strip()).resolve()
            try:
                rpfx = rt.relative_to(tl).as_posix()
                if rpfx == ".":
                    rpfx = ""
            except ValueError:
                return None
            return tl, rpfx
        def _strip_pfx(rp, pfx):
            if not pfx:
                return rp
            return rp[len(pfx) + 1:] if rp.startswith(pfx + "/") else None
        def _parse_ns_z(raw_b, pfx):
            res = {}
            toks = raw_b.split(b"\x00")
            i, n = 0, len(toks)
            while i < n:
                t = toks[i]
                i += 1
                if not t:
                    continue
                ps = t.decode("utf-8", errors="replace").split("\t", 2)
                if len(ps) < 3:
                    continue
                av = None if ps[0] == "-" else (int(ps[0]) if ps[0].isdigit() else None)
                dv = None if ps[1] == "-" else (int(ps[1]) if ps[1].isdigit() else None)
                if ps[2] == "":
                    if i + 1 < n:
                        new_p = toks[i + 1].decode("utf-8", errors="replace")
                        i += 2
                        mp = _strip_pfx(new_p, pfx)
                        if mp is not None:
                            res[mp] = (av, dv)
                else:
                    mp = _strip_pfx(ps[2], pfx)
                    if mp is not None:
                        res[mp] = (av, dv)
            return res
        def _parse_porc_z(raw_b, pfx):
            toks = raw_b.split(b"\x00")
            out = []
            i, n = 0, len(toks)
            while i < n:
                t = toks[i]
                i += 1
                if len(t) < 4:
                    continue
                xy = t[:2].decode("ascii", errors="replace")
                rp = t[3:].decode("utf-8", errors="replace")
                if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
                    if i < n:
                        i += 1
                mp = _strip_pfx(rp, pfx)
                if mp is None:
                    continue
                if xy == "??":
                    stt, unt = "A", True
                elif "U" in xy or xy in {"AA", "DD"}:
                    stt, unt = "U", False
                elif xy[0] == "D" or xy[1] == "D":
                    stt, unt = "D", False
                elif xy[0] == "A" or xy[1] == "A":
                    stt, unt = "A", False
                elif xy[0] == "R" or xy[1] == "R":
                    stt, unt = "R", False
                else:
                    stt, unt = "M", False
                out.append({"path": mp, "status": stt, "untracked": unt})
            return out

        root = Path(p.get("cwd") or "").expanduser().resolve()
        if not root.is_dir():
            raise RuntimeError(f"not_found:dir missing {root}")

        if op == "browse_workspace":
            rel_dir = str(p.get("rel_dir") or "")
            target = _resolve_under(root, rel_dir)
            if not target.is_dir():
                raise RuntimeError(f"not_found:dir missing {rel_dir}")
            show_hidden = bool(p.get("show_hidden", False))
            scanned = []
            with os.scandir(target) as it:
                for de in it:
                    name = de.name
                    if name == ".git" or (not show_hidden and name.startswith(".")):
                        continue
                    try:
                        lst = de.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISLNK(lst.st_mode):
                        try:
                            res_p = Path(de.path).resolve()
                        except OSError:
                            continue
                        if res_p != root and root not in res_p.parents:
                            continue
                        try:
                            st_r = res_p.stat()
                        except OSError:
                            continue
                    else:
                        st_r = lst
                    is_dir = stat.S_ISDIR(st_r.st_mode)
                    if not is_dir and not stat.S_ISREG(st_r.st_mode):
                        continue
                    scanned.append((not is_dir, name.lower(), {
                        "name": name,
                        "path": Path(de.path).relative_to(root).as_posix(),
                        "kind": "directory" if is_dir else "file",
                        "size": 0 if is_dir else int(st_r.st_size),
                        "mtime_ms": int(st_r.st_mtime * 1000),
                    }))
            scanned.sort(key=lambda x: (x[0], x[1]))
            total_e = len(scanned)
            trunc = total_e > 400
            entries = [x[2] for x in scanned[:400]]
            cur_rel = "" if target == root else target.relative_to(root).as_posix()
            parent_rel = None if not cur_rel else ("" if "/" not in cur_rel else cur_rel.rsplit("/", 1)[0])
            return {"root": str(root), "dir": cur_rel, "parent": parent_rel, "truncated": trunc, "total": total_e, "entries": entries}

        if op == "read_workspace_file":
            rel_path = str(p.get("rel_path") or "")
            cap = max(4096, min(1024 * 1024, int(p.get("max_bytes", 262144))))
            commit = str(p.get("commit") or "").strip()
            if commit:
                if any(c not in "0123456789abcdefABCDEF" for c in commit):
                    raise RuntimeError("bad_request:invalid commit sha")
                ps = _val_parts(rel_path)
                if not ps:
                    raise RuntimeError("bad_request:missing rel_path")
                clean_rel = "/".join(ps)
                sc = _git_scope(root)
                if not sc:
                    raise RuntimeError("not_found:not a git repo")
                tl, rpfx = sc
                repo_rel = f"{rpfx}/{clean_rel}" if rpfx else clean_rel
                rc_s, raw_b, _, trunc = _git_bytes(["show", f"{commit}:{repo_rel}"], tl, timeout=10.0, max_out=cap + 1)
                if rc_s != 0 and not trunc:
                    raise RuntimeError(f"not_found:{clean_rel} at {commit[:8]}")
                if len(raw_b) > cap:
                    raw_b = raw_b[:cap]
                    trunc = True
                nm = Path(clean_rel).name
                ext = Path(clean_rel).suffix.lower()
                mime = mimetypes.guess_type(nm)[0] or "text/plain"
                is_bin = b"\x00" in raw_b[:8192]
                return {"path": clean_rel, "name": nm, "size": len(raw_b), "mtime_ms": 0, "mime": mime, "is_binary": is_bin, "is_image": False, "is_markdown": (not is_bin) and (ext in _MD_EXTS), "truncated": trunc, "text": "" if is_bin else raw_b.decode("utf-8", errors="replace")}
            fd, st_r, clean_rel = _open_reg(root, rel_path)
            with os.fdopen(fd, "rb") as fh:
                raw_b = fh.read(cap + 1)
            nm = Path(clean_rel).name
            ext = Path(clean_rel).suffix.lower()
            mime = mimetypes.guess_type(nm)[0] or "text/plain"
            if ext in _SAFE_IMG_EXTS:
                sniffed = _sniff_img(ext, raw_b[:32])
                if sniffed:
                    return {"path": clean_rel, "name": nm, "size": int(st_r.st_size), "mtime_ms": int(st_r.st_mtime * 1000), "mime": sniffed, "is_binary": True, "is_image": True, "is_markdown": False, "truncated": False, "text": ""}
            trunc = len(raw_b) > cap
            if trunc:
                raw_b = raw_b[:cap]
            if b"\x00" in raw_b[:8192]:
                return {"path": clean_rel, "name": nm, "size": int(st_r.st_size), "mtime_ms": int(st_r.st_mtime * 1000), "mime": mime, "is_binary": True, "is_image": False, "is_markdown": False, "truncated": False, "text": ""}
            return {"path": clean_rel, "name": nm, "size": int(st_r.st_size), "mtime_ms": int(st_r.st_mtime * 1000), "mime": mime, "is_binary": False, "is_image": False, "is_markdown": ext in _MD_EXTS, "truncated": trunc, "text": raw_b.decode("utf-8", errors="replace")}

        if op == "read_workspace_binary":
            rel_path = str(p.get("rel_path") or "")
            fd, st_r, clean_rel = _open_reg(root, rel_path)
            ext = Path(clean_rel).suffix.lower()
            if ext not in _SAFE_IMG_EXTS:
                os.close(fd)
                raise RuntimeError("forbidden:only raster image preview supported")
            if st_r.st_size > 12 * 1024 * 1024:
                os.close(fd)
                raise RuntimeError("too_large:image exceeds 12MB")
            with os.fdopen(fd, "rb") as fh:
                raw_b = fh.read(12 * 1024 * 1024 + 1)
            if len(raw_b) > 12 * 1024 * 1024:
                raise RuntimeError("too_large:image exceeds 12MB")
            media = _sniff_img(ext, raw_b[:32])
            if not media:
                raise RuntimeError("bad_request:invalid image header")
            return {"b64": base64.b64encode(raw_b).decode("ascii"), "media": media}

        if op == "git_status":
            sc = _git_scope(root)
            scope = str(p.get("scope") or "wt").strip()
            if not sc:
                return {"is_git_repo": False, "toplevel": "", "branch": "", "scope": scope or "wt", "files": [], "commits": [], "total_added": 0, "total_removed": 0, "total_files": 0, "truncated": False}
            tl, rpfx = sc
            sp_args = ["--", f":(literal){rpfx}"] if rpfx else []
            rc_b, br_b, _, _ = _git_bytes(["rev-parse", "--abbrev-ref", "HEAD"], tl, timeout=5.0, max_out=4096)
            branch = br_b.decode("utf-8", errors="replace").strip() if rc_b == 0 else ""
            rc_l, log_b, _, _ = _git_bytes(["log", "-n", "20", "--format=%H%x1f%h%x1f%s%x1f%cr%x1f%an", *sp_args], tl, timeout=6.0, max_out=65536)
            commits = []
            if rc_l == 0:
                for ln in log_b.decode("utf-8", errors="replace").splitlines():
                    ps = ln.split("\x1f")
                    if len(ps) >= 5:
                        commits.append({"sha": ps[0], "short": ps[1], "subject": ps[2], "time": ps[3], "author": ps[4]})
            files = []
            total_f = 0
            trunc = False
            if scope.startswith("commit:"):
                sha = scope[7:].strip()
                if not sha or any(c not in "0123456789abcdefABCDEF" for c in sha):
                    raise RuntimeError("bad_request:invalid commit sha")
                rc1, ns_b, _, _ = _git_bytes(["show", "--numstat", "-z", "--no-textconv", "--format=", sha, *sp_args], tl)
                rc2, st_b, _, _ = _git_bytes(["show", "--name-status", "-z", "--no-textconv", "--format=", sha, *sp_args], tl)
                if rc1 != 0 or rc2 != 0:
                    raise RuntimeError(f"not_found:commit {sha}")
                ns = _parse_ns_z(ns_b, rpfx)
                toks = st_b.split(b"\x00")
                idx = 0
                while idx < len(toks):
                    cb = toks[idx]
                    idx += 1
                    if not cb:
                        continue
                    code = cb.decode("ascii", errors="replace").strip()
                    if not code:
                        continue
                    if code[0] in ("R", "C") and idx + 1 < len(toks):
                        fp = toks[idx + 1].decode("utf-8", errors="replace")
                        idx += 2
                    elif idx < len(toks):
                        fp = toks[idx].decode("utf-8", errors="replace")
                        idx += 1
                    else:
                        break
                    mp = _strip_pfx(fp, rpfx)
                    if mp is None:
                        continue
                    a, r_cnt = ns.get(mp, (None, None))
                    files.append({"path": mp, "status": code[:1] if code[:1] in {"A", "D", "R", "C", "M", "T"} else "M", "untracked": False, "added": a, "removed": r_cnt})
                total_f = len(files)
                if total_f > 500:
                    trunc = True
                    files = files[:500]
            else:
                scope = "wt"
                rc_st, st_b, _, st_trunc = _git_bytes(["status", "--porcelain=v1", "-z", "-uall", *sp_args], tl)
                rc_hd, _, _, _ = _git_bytes(["rev-parse", "--verify", "HEAD"], tl, timeout=4.0, max_out=256)
                if rc_hd == 0:
                    rc_ns, ns_b, _, _ = _git_bytes(["diff", "--numstat", "-z", "--no-textconv", "HEAD", *sp_args], tl)
                else:
                    rc_ns, ns_b, _, _ = _git_bytes(["diff", "--cached", "--numstat", "-z", "--no-textconv", *sp_args], tl)
                ns = _parse_ns_z(ns_b, rpfx) if rc_ns == 0 else {}
                parsed = _parse_porc_z(st_b, rpfx) if (rc_st == 0 or st_trunc) else []
                total_f = len(parsed)
                if total_f > 500 or st_trunc:
                    trunc = True
                    parsed = parsed[:500]
                for row in parsed:
                    rp = row["path"]
                    a, r_cnt = ns.get(rp, (None, None))
                    if row["untracked"] and a is None:
                        try:
                            fd, st_u, _ = _open_reg(root, rp)
                            if st_u.st_size <= 2 * 1024 * 1024:
                                with os.fdopen(fd, "rb") as fh:
                                    rb = fh.read(2 * 1024 * 1024 + 1)
                                if len(rb) <= 2 * 1024 * 1024 and b"\x00" not in rb[:8192]:
                                    a, r_cnt = rb.count(b"\n") + (1 if rb and not rb.endswith(b"\n") else 0), 0
                            else:
                                os.close(fd)
                        except Exception:
                            pass
                    files.append({"path": rp, "status": row["status"], "untracked": row["untracked"], "added": a, "removed": r_cnt})
            ta = sum(int(f["added"]) for f in files if isinstance(f.get("added"), int))
            tr = sum(int(f["removed"]) for f in files if isinstance(f.get("removed"), int))
            return {"is_git_repo": True, "toplevel": str(tl), "branch": branch, "scope": scope, "files": files, "commits": commits, "total_added": ta, "total_removed": tr, "total_files": total_f, "truncated": trunc}

        if op == "git_diff":
            sc = _git_scope(root)
            if not sc:
                raise RuntimeError("not_found:not a git repo")
            tl, rpfx = sc
            raw_p = str(p.get("path") or "")
            clean_p = "/".join(_val_parts(raw_p)) if raw_p.strip() else ""
            repo_target = f"{rpfx}/{clean_p}" if (rpfx and clean_p) else (clean_p or rpfx)
            p_args = ["--", f":(literal){repo_target}"] if repo_target else []
            commit = str(p.get("commit") or "").strip()
            cap = max(8192, min(1024 * 1024, int(p.get("max_bytes", 262144))))
            if commit:
                if any(c not in "0123456789abcdefABCDEF" for c in commit):
                    raise RuntimeError("bad_request:invalid commit sha")
                rc_d, raw_patch, _, trunc = _git_bytes(["show", "--no-ext-diff", "--no-textconv", "--format=", commit, *p_args], tl, timeout=12.0, max_out=cap + 1)
                if rc_d != 0 and not trunc:
                    raise RuntimeError(f"not_found:diff for {commit}")
                patch = raw_patch[:cap].decode("utf-8", errors="replace")
                is_bin = "Binary files " in patch or "GIT binary patch" in patch
                return {"path": clean_p, "commit": commit, "patch": patch, "is_binary": is_bin, "truncated": trunc or len(raw_patch) > cap}
            rc_hd, _, _, _ = _git_bytes(["rev-parse", "--verify", "HEAD"], tl, timeout=4.0, max_out=256)
            cmd = (["diff", "--no-ext-diff", "--no-textconv", "HEAD"] if rc_hd == 0 else ["diff", "--cached", "--no-ext-diff", "--no-textconv"]) + p_args
            rc_d, raw_patch, _, trunc = _git_bytes(cmd, tl, timeout=12.0, max_out=cap + 1)
            if rc_d != 0 and not trunc:
                raise RuntimeError("io_error:git diff failed")
            patch = raw_patch[:cap].decode("utf-8", errors="replace")
            is_trunc = trunc or len(raw_patch) > cap
            if not patch.strip() and clean_p:
                rc_st, st_b, _, _ = _git_bytes(["status", "--porcelain=v1", "-z", "-uall", "--", f":(literal){repo_target}"], tl, timeout=6.0, max_out=16384)
                entries = _parse_porc_z(st_b, rpfx) if rc_st == 0 else []
                if any(e["path"] == clean_p and e.get("untracked") for e in entries):
                    fd, _, c_rel = _open_reg(root, clean_p)
                    with os.fdopen(fd, "rb") as fh:
                        rb = fh.read(cap + 1)
                    if b"\x00" in rb[:8192]:
                        return {"path": clean_p, "commit": "", "patch": "", "is_binary": True, "truncated": False}
                    u_trunc = len(rb) > cap
                    if u_trunc:
                        rb = rb[:cap]
                    lns = rb.decode("utf-8", errors="replace").splitlines()
                    patch = "\n".join([f"diff --git a/{c_rel} b/{c_rel}", "new file mode 100644", "--- /dev/null", f"+++ b/{c_rel}", f"@@ -0,0 +1,{len(lns)} @@", *[f"+{x}" for x in lns]])
                    return {"path": clean_p, "commit": "", "patch": patch, "is_binary": False, "truncated": u_trunc}
            is_bin = "Binary files " in patch or "GIT binary patch" in patch
            return {"path": clean_p, "commit": "", "patch": patch, "is_binary": is_bin, "truncated": is_trunc}
    if op == "sync_agent_assets":
        script_text = str(p.get("script") or "")
        skills_map = p.get("skills") if isinstance(p.get("skills"), dict) else {}
        register_mcp = bool(p.get("register_mcp", True))
        marker = str(p.get("marker") or "<!-- akashic-herdr-managed-skill -->")
        home_dir = Path.home()
        bdir = _mcp_sock_path().parent
        bdir.mkdir(parents=True, exist_ok=True)
        os.chmod(bdir, 0o700)

        def _atomic_w(target_p, txt, mode=None):
            target_p.parent.mkdir(parents=True, exist_ok=True)
            tmp_p = target_p.parent / f".{target_p.name}.{secrets.token_hex(6)}.tmp"
            try:
                tmp_p.write_text(txt, encoding="utf-8")
                if mode is not None:
                    os.chmod(tmp_p, mode)
                elif target_p.is_file():
                    try:
                        os.chmod(tmp_p, stat.S_IMODE(target_p.stat().st_mode))
                    except OSError:
                        pass
                tmp_p.replace(target_p)
            except BaseException:
                tmp_p.unlink(missing_ok=True)
                raise

        sp_file = bdir / "mcp-server.py"
        if script_text:
            cur_s = sp_file.read_text(encoding="utf-8") if sp_file.is_file() else ""
            if cur_s != script_text:
                _atomic_w(sp_file, script_text, mode=0o755)
            else:
                os.chmod(sp_file, 0o755)
        grouped = {}
        for rel, content in skills_map.items():
            if not isinstance(rel, str) or not isinstance(content, str):
                continue
            top = rel.split("/", 1)[0]
            grouped.setdefault(top, {})[rel] = content
        roots = [home_dir / ".agents" / "skills"]
        codex_dir = home_dir / ".codex"
        if codex_dir.is_dir():
            roots.append(codex_dir / "skills")
        written = []
        for sroot in roots:
            for top, entries in grouped.items():
                sk_md = sroot / top / "SKILL.md"
                if sk_md.is_file():
                    try:
                        if marker not in sk_md.read_text(encoding="utf-8"):
                            continue
                    except OSError:
                        continue
                for rel, content in entries.items():
                    target = sroot / rel
                    if target.is_file():
                        try:
                            if target.read_text(encoding="utf-8") == content:
                                continue
                        except OSError:
                            continue
                    _atomic_w(target, content)
                    written.append(str(target))
        registered = []
        if register_mcp:
            gdir = home_dir / ".gemini"
            if gdir.is_dir():
                acfg = gdir / "config" / "mcp_config.json"
                data = {}
                if acfg.is_file():
                    try:
                        parsed = json.loads(acfg.read_text(encoding="utf-8"))
                        data = parsed if isinstance(parsed, dict) else None
                    except Exception:
                        data = None
                if data is not None:
                    raw_srvs = data.get("mcpServers")
                    if raw_srvs is None:
                        srvs = {}
                        data["mcpServers"] = srvs
                    elif isinstance(raw_srvs, dict):
                        srvs = raw_srvs
                    else:
                        srvs = None
                    if srvs is not None:
                        desired = {"command": "python3", "args": [str(sp_file)], "disabled": False}
                        cur_e = srvs.get("akashic")
                        is_ours = isinstance(cur_e, dict) and cur_e.get("command") == "python3" and cur_e.get("args") == [str(sp_file)]
                        is_old = (
                            isinstance(cur_e, dict)
                            and cur_e.get("command") == "python3"
                            and isinstance(cur_e.get("args"), list)
                            and len(cur_e["args"]) == 1
                            and str(cur_e["args"][0]).endswith("/.cache/akashic-herdr/mcp-server.py")
                        )
                        if cur_e is None or (is_old and not is_ours and cur_e.get("disabled") is not True):
                            srvs["akashic"] = desired
                            _atomic_w(acfg, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
                            registered.append(f"agy:{acfg}")
        return {"script_path": str(sp_file), "socket_path": str(_mcp_sock_path()), "written_skills": written, "registered": registered}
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
start_mcp_socket_server()
emit({"kind": "hello", "home": str(Path.home()), "mcp_socket": str(_mcp_sock_path())})
_ASYNC_OPS = {"model_catalog", "list_files", "browse_workspace", "read_workspace_file", "read_workspace_binary", "git_status", "git_diff", "sync_agent_assets"}
_ASYNC_SEM = threading.BoundedSemaphore(16)

def _run_async_req(req):
    try:
        respond(req)
    finally:
        _ASYNC_SEM.release()

with ThreadPoolExecutor(max_workers=4) as worker_pool:
    for raw in sys.stdin:
        if not raw.strip():
            continue
        req = json.loads(raw)
        if req.get("kind") == "reverse_res":
            rrid = str(req.get("id") or "")
            with _REV_LOCK:
                waiter = _REV_PENDING.get(rrid)
            if waiter is not None:
                ev, slot = waiter
                slot[0] = {"error": req["error"]} if req.get("error") else {"result": req.get("result") or {}}
                ev.set()
            continue
        if req.get("op") in _ASYNC_OPS:
            if not _ASYNC_SEM.acquire(blocking=False):
                emit({"kind": "res", "id": req.get("id"), "error": {"code": "busy", "message": "远端工作区并发请求过多，请稍后重试"}})
            else:
                worker_pool.submit(_run_async_req, req)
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
        reverse_handler: ReverseHandler | None = None,
        mcp_socket_path: str = "",
    ) -> None:
        self.machine = machine
        self._host_streams = host_streams
        self._local_on_host = local_on_host
        self._reverse_handler = reverse_handler
        self._mcp_socket_path = mcp_socket_path
        self._proc: asyncio.subprocess.Process | None = None
        self._stream_id: str | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._disconnected = asyncio.Event()
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._reverse_tasks: set[asyncio.Task[None]] = set()
        self._conn_gen: int = 0
        self._callbacks: set[EventCallback] = set()
        self._lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self.last_sub_error = ""
        self._subscription_ready = False
        self.remote_home: str = ""
        self.remote_mcp_socket: str = ""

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
            self.remote_mcp_socket = str(msg.get("mcp_socket") or "")
        elif kind == "reverse_req":
            rrid = str(msg.get("id") or "")
            op = str(msg.get("op") or "")
            raw_params = msg.get("params")
            params: dict[str, Any] = dict(raw_params) if isinstance(raw_params, dict) else {}
            if rrid:
                gen = self._conn_gen
                task = asyncio.create_task(self._dispatch_reverse(rrid, op, params, gen))
                self._reverse_tasks.add(task)
                task.add_done_callback(self._reverse_tasks.discard)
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
        elif kind == "sub_error":
            self._subscription_ready = False
            self.last_sub_error = str(msg.get("message") or "subscription failed")
        elif kind in ("ready", "event"):
            if kind == "ready":
                self._subscription_ready = True
            payload = {"event": "ready"} if kind == "ready" else msg.get("payload")
            if isinstance(payload, dict):
                for cb in list(self._callbacks):
                    asyncio.create_task(cb(payload))

    def _fail_pending(self) -> None:
        self._subscription_ready = False
        self._conn_gen += 1
        err = self._disconnect_error()
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(err)
        self._pending.clear()
        for task in list(self._reverse_tasks):
            if not task.done():
                task.cancel()
        self._reverse_tasks.clear()

    async def _dispatch_reverse(self, rid: str, op: str, params: dict[str, Any], conn_gen: int) -> None:
        handler = self._reverse_handler
        if handler is None:
            reply: dict[str, Any] = {"kind": "reverse_res", "id": rid, "error": {"code": "unavailable", "message": "MCP 反向通道未启用"}}
        else:
            try:
                result = await handler(op, params)
                reply = {"kind": "reverse_res", "id": rid, "result": result}
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.debug("Reverse request failed", exc_info=True)
                reply = {"kind": "reverse_res", "id": rid, "error": {"code": "error", "message": str(exc)}}
        if conn_gen != self._conn_gen or self._disconnected.is_set():
            return
        try:
            payload = (json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8")
            await self._write_payload(payload, timeout=15.0)
        except Exception:
            logger.debug("Reverse reply failed", exc_info=True)

    def _build_argv(self) -> tuple[str, ...]:
        # Linux 4 KiB 页下单个参数上限为 128 KiB，SSH 会把整个远端命令放进一个参数。
        script_b64 = base64.b64encode(zlib.compress(REMOTE_BRIDGE_SCRIPT.encode("utf-8"))).decode("ascii")
        cfg_b64 = base64.b64encode(
            json.dumps(
                {
                    "event_kinds": list(EVENT_KINDS),
                    "pane_event_kinds": list(PANE_EVENT_KINDS),
                    "pane_topology_events": sorted(PANE_TOPOLOGY_EVENTS | {k.replace(".", "_") for k in PANE_TOPOLOGY_EVENTS}),
                    "session": self.machine.session or "default",
                    "socket_path": self.machine.socket_path or "",
                    "herdr_bin": self.machine.herdr_bin or "",
                    "mcp_socket_path": self._mcp_socket_path,
                }
            ).encode("utf-8")
        ).decode("ascii")
        command = (
            "python3", "-u", "-c",
            "import base64,sys,zlib; exec(zlib.decompress(base64.b64decode(sys.argv[1])))",
            script_b64, cfg_b64,
        )
        if self._local_on_host:
            return command
        if not self.machine.ssh_target:
            raise HerdrUnavailableError(f"机器 {self.machine.id} 未配置 ssh_target")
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
            shlex.join(command),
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
        except asyncio.CancelledError:
            return
        except Exception:
            logger.debug("Herdr stderr stream closed", exc_info=True)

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
            logger.debug("Herdr stdout stream closed", exc_info=True)
        finally:
            disconnected.set()
            if self._stream_id == identity:
                self._stream_id = None
            try:
                await streams.close(ctx, owner_key, identity=identity)
            except Exception:
                logger.debug("Herdr stream cleanup failed", exc_info=True)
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
        except TimeoutError as exc:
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
        stop_task = asyncio.create_task(stop.wait())
        disc_task = asyncio.create_task(disconnected.wait())
        try:
            # The initial snapshot RPC may have started the bridge before subscribe().
            if self._subscription_ready:
                await on_event({"event": "ready"})
            done, _ = await asyncio.wait({stop_task, disc_task}, return_when=asyncio.FIRST_COMPLETED)
            if disc_task in done and not stop.is_set():
                raise self._disconnect_error()
        finally:
            stop_task.cancel()
            disc_task.cancel()
            self._callbacks.discard(on_event)

    async def locate_transcript(
        self,
        agent: str,
        kind: str,
        value: str,
        cwd: str,
        pane_id: str = "",
        *,
        terminal_title: str = "",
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
                "terminal_title": terminal_title,
                "since_ms": since_ms,
                "excluded_ids": sorted(excluded_ids) if excluded_ids else [],
                "has_cwd_rival": has_cwd_rival,
            },
        )
        path = res.get("path")
        return str(path) if isinstance(path, str) and path else None

    async def foreground_profile(self, pane_id: str, agent: str) -> dict[str, str]:
        return await self._request("foreground_profile", {"pane_id": pane_id, "agent": agent}, timeout=6.0)

    async def session_metas(self, items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        if not items:
            return {}
        res = await self._request("session_metas", {"items": items}, timeout=12.0)
        raw = res.get("metas")
        if not isinstance(raw, dict):
            return {}
        return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}

    async def read_agy_full_lines(self, path: str, steps: list[int]) -> dict[int, dict[str, Any]]:
        if not steps:
            return {}
        res = await self._request("read_agy_full", {"path": path, "steps": steps}, timeout=15.0)
        raw_recs = res.get("records")
        if not isinstance(raw_recs, dict):
            return {}
        return {int(k): v for k, v in raw_recs.items() if str(k).isdigit() and isinstance(v, dict)}

    async def file_mtime(self, path: str) -> int | None:
        return (await self._request("file_stat", {"path": path}, timeout=3.0)).get("mtime_ms")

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

    async def list_files(self, cwd: str, query: str = "", limit: int = 50) -> list[dict[str, str]]:
        res = await self._request("list_files", {"cwd": cwd, "query": query, "limit": limit}, timeout=15.0)
        raw_files = res.get("files")
        return [dict(item) for item in raw_files if isinstance(item, dict)] if isinstance(raw_files, list) else []

    async def browse_workspace(self, cwd: str, rel_dir: str = "", *, show_hidden: bool = False) -> dict[str, Any]:
        return await self._request("browse_workspace", {"cwd": cwd, "rel_dir": rel_dir, "show_hidden": show_hidden}, timeout=15.0)

    async def read_workspace_file(self, cwd: str, rel_path: str, *, max_bytes: int = 262_144, commit: str = "") -> dict[str, Any]:
        return await self._request(
            "read_workspace_file",
            {"cwd": cwd, "rel_path": rel_path, "max_bytes": max_bytes, "commit": commit},
            timeout=20.0,
        )

    async def read_workspace_binary(self, cwd: str, rel_path: str) -> tuple[bytes, str]:
        res = await self._request("read_workspace_binary", {"cwd": cwd, "rel_path": rel_path}, timeout=25.0)
        return base64.b64decode(res.get("b64") or ""), str(res.get("media") or "application/octet-stream")

    async def git_status(self, cwd: str, scope: str = "wt") -> dict[str, Any]:
        return await self._request("git_status", {"cwd": cwd, "scope": scope}, timeout=20.0)

    async def git_diff(self, cwd: str, path: str = "", commit: str = "", *, max_bytes: int = 262_144) -> dict[str, Any]:
        return await self._request("git_diff", {"cwd": cwd, "path": path, "commit": commit, "max_bytes": max_bytes}, timeout=20.0)

    async def sync_agent_assets(
        self,
        script: str,
        skills: dict[str, str],
        *,
        register_mcp: bool = True,
        marker: str = "<!-- akashic-herdr-managed-skill -->",
    ) -> dict[str, Any]:
        return await self._request(
            "sync_agent_assets",
            {"script": script, "skills": skills, "register_mcp": register_mcp, "marker": marker},
            timeout=20.0,
        )

    async def close(self) -> None:
        self._conn_gen += 1
        self._disconnected.set()
        for task in list(self._reverse_tasks):
            if not task.done():
                task.cancel()
        self._reverse_tasks.clear()
        for task in (self._reader_task, self._stderr_task):
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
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
                logger.debug("Herdr stream cleanup failed", exc_info=True)
        if self._proc and self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except TimeoutError:
                self._proc.kill()
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=2.0)
                except TimeoutError:
                    pass
        self._proc = None

"""Read-only CLI model discovery; the same bounded program runs locally or in the SSH bridge."""
from __future__ import annotations

import json

# This program never accepts user-supplied executable names, shell syntax or CLI arguments.
PROBE_SOURCE = r'''
import json, os, re, shutil, subprocess
from pathlib import Path

def _codex_speeds(model):
    # CLI 配置名是 fast，模型目录里的服务标识是 priority。
    tiers = model.get("service_tiers") or model.get("serviceTiers")
    if not tiers:
        tiers = model.get("additional_speed_tiers") or model.get("additionalSpeedTiers")
    speeds = []
    for tier in tiers if isinstance(tiers, list) else []:
        name = tier.get("id") if isinstance(tier, dict) else tier
        speed = "fast" if name == "priority" else name
        if speed in ("fast", "ultrafast") and speed not in speeds:
            speeds.append(speed)
    return speeds

def _read_codex_models_cache():
    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    cache_path = codex_home / "models_cache.json"
    if not cache_path.is_file():
        return []
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = raw.get("models") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    if not isinstance(rows, list):
        return []
    models = []
    for m in rows:
        if not isinstance(m, dict):
            continue
        vis = m.get("visibility")
        if vis is not None and vis != "list":
            continue
        slug = str(m.get("slug") or m.get("model") or "").strip()
        if not slug:
            continue
        label = str(m.get("display_name") or m.get("displayName") or slug).strip()
        desc = str(m.get("description") or "").strip()
        levels = m.get("supported_reasoning_levels") or m.get("supportedReasoningEfforts") or []
        efforts = []
        if isinstance(levels, list):
            for lv in levels:
                if isinstance(lv, dict):
                    eff = str(lv.get("effort") or lv.get("reasoningEffort") or "").strip()
                    if eff and eff not in efforts:
                        efforts.append(eff)
        default_eff = str(m.get("default_reasoning_level") or m.get("defaultReasoningEffort") or "").strip()
        models.append({
            "id": slug,
            "label": label,
            "note": desc[:80],
            "efforts": efforts,
            "default_effort": default_eff,
            "speeds": _codex_speeds(m),
        })
    return models

def probe_catalog(kind):
    if kind not in {"codex", "agy", "claude", "opencode"}:
        return {"state": "unsupported", "models": []}
    env = dict(os.environ, NO_COLOR="1")
    extra_bins = [str(Path.home() / ".local" / "bin"), str(Path.home() / ".cargo" / "bin"), "/usr/local/bin"]
    cur_path = env.get("PATH", os.defpath)
    parts = [p for p in extra_bins if p not in cur_path.split(os.pathsep)]
    env["PATH"] = os.pathsep.join(parts + ([cur_path] if cur_path else []))
    binary = shutil.which(kind, path=env["PATH"])
    if not binary:
        return {"state": "missing", "models": []}
    if kind == "claude":
        return {
            "state": "ready",
            "models": [
                {"id": "sonnet", "label": "Claude Sonnet", "note": "日常均衡", "efforts": []},
                {"id": "opus", "label": "Claude Opus", "note": "深度推理与复杂重构", "efforts": []},
                {"id": "haiku", "label": "Claude Haiku", "note": "快速轻量", "efforts": []},
            ],
        }
    def request(method, key=None, params=None):
        return json.dumps({"method": method, **({"id": key, "params": params} if key else {})})
    try:
        if kind == "codex":
            models = _read_codex_models_cache()
            if models:
                return {"state": "ready", "models": models}
            proc = subprocess.Popen([binary, "app-server"], text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
            try:
                proc.stdin.write(request("initialize", 1, {"clientInfo": {"name": "akashic_herdr", "version": "1"}}) + "\n" + request("initialized") + "\n" + request("model/list", 2, {"limit": 100}) + "\n")
                proc.stdin.flush()
                import selectors
                from time import monotonic
                deadline = monotonic() + 9
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    buf = b""
                    reply = {}
                    while monotonic() < deadline:
                        if not selector.select(max(0, deadline - monotonic())):
                            break
                        chunk = os.read(proc.stdout.fileno(), 65536)
                        if not chunk or len(buf) > 1024 * 1024:
                            break
                        buf += chunk
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            msg = json.loads(line)
                            if msg.get("id") == 2:
                                reply = msg
                                break
                        if reply:
                            break
            finally:
                proc.kill()
                proc.communicate()
            if "error" in reply:
                msg = str(reply["error"].get("message", "")).lower()
                return {"state": "login_required" if any(word in msg for word in ("auth", "sign in", "login")) else "unavailable", "models": []}
            data = reply.get("result", {}).get("data", [])
            models = [
                {
                    "id": m["model"],
                    "label": m.get("displayName") or m["model"],
                    "note": str(m.get("description") or "")[:80],
                    "efforts": [e["reasoningEffort"] for e in m.get("supportedReasoningEfforts", []) if isinstance(e, dict) and e.get("reasoningEffort")],
                    "default_effort": str(m.get("defaultReasoningEffort") or ""),
                    "speeds": _codex_speeds(m),
                }
                for m in data if isinstance(m, dict) and m.get("model") and not m.get("hidden")
            ]
        elif kind == "agy":
            result = subprocess.run([binary, "models"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=18, env=env)
            raw_err = result.stderr or ""
            raw_out = result.stdout or ""
            if result.returncode:
                combined = raw_out + "\n" + raw_err
                return {"state": "login_required" if re.search(r"sign in|log in|authenticat", combined, re.I) else "unavailable", "models": []}
            models = []
            seen = set()
            for raw_line in raw_out.splitlines():
                # Strip spinner overwrites ending in \r if any.
                line = raw_line.rsplit("\r", 1)[-1].strip()
                if not line or line.startswith(("Fetching", "Available", "Usage", "─", "—")):
                    continue
                if "\t" in line:
                    mid, label = line.split("\t", 1)
                    mid, label = mid.strip(), label.strip()
                else:
                    parts = re.split(r"\s{2,}", line, maxsplit=1)
                    mid = parts[0].lstrip("-*• ").strip()
                    label = parts[1].strip() if len(parts) > 1 else mid
                if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]{2,}$", mid):
                    continue
                if mid in seen:
                    continue
                seen.add(mid)
                models.append({"id": mid, "label": label or mid, "note": "", "efforts": []})
        else:
            result = subprocess.run([binary, "models"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15, env=env)
            raw = (result.stdout or "") + "\n" + (result.stderr or "")
            if result.returncode:
                return {"state": "login_required" if re.search(r"sign in|log in|authenticat", raw, re.I) else "unavailable", "models": []}
            ids = list(dict.fromkeys(re.findall(r"^([\w.-]+/[\w./:-]+)\s*$", result.stdout or "", re.M)))
            models = [{"id": m, "label": m, "note": "", "efforts": []} for m in ids[:100]]
        return {"state": "ready" if models else "unavailable", "models": models}
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return {"state": "unavailable", "models": []}
'''


def read_probe_output(raw: bytes) -> dict[str, object]:
    value: dict[str, object] = json.loads(raw)
    return value

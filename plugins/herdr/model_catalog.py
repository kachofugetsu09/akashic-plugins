"""Read-only CLI model discovery; the same bounded program runs locally or in the SSH bridge."""
from __future__ import annotations

import json

# This program never accepts user-supplied executable names, shell syntax or CLI arguments.
PROBE_SOURCE = r'''
import json, os, re, shutil, subprocess
from pathlib import Path

def probe_catalog(kind):
    if kind not in {"codex", "agy", "claude", "opencode"}:
        return {"state": "unsupported", "models": []}
    env = dict(os.environ, NO_COLOR="1")
    env["PATH"] = str(Path.home() / ".local" / "bin") + os.pathsep + str(Path.home() / ".cargo" / "bin") + os.pathsep + env.get("PATH", os.defpath)
    binary = shutil.which(kind, path=env["PATH"])
    if not binary:
        return {"state": "missing", "models": []}
    if kind == "claude":
        return {"state": "unsupported", "models": []}
    def request(method, key=None, params=None):
        return json.dumps({"method": method, **({"id": key, "params": params} if key else {})})
    try:
        if kind == "codex":
            proc = subprocess.Popen([binary, "app-server"], text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
            try:
                proc.stdin.write(request("initialize", 1, {"clientInfo": {"name": "akashic_herdr", "version": "1"}}) + "\n" + request("initialized") + "\n" + request("model/list", 2, {"limit": 100}) + "\n")
                proc.stdin.flush()
                # Keep stdin open: app-server exits on EOF, possibly before servicing model/list.
                import selectors
                from time import monotonic
                deadline = monotonic() + 7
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
            models = [{"id": m["model"], "label": m.get("displayName") or m["model"], "note": "", "efforts": [e["reasoningEffort"] for e in m.get("supportedReasoningEfforts", [])]} for m in data if m.get("model") and not m.get("hidden")]
        else:
            result = subprocess.run([binary, "models"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8, env=env)
            raw = result.stdout + "\n" + result.stderr
            if result.returncode:
                return {"state": "login_required" if re.search(r"sign in|log in|authenticat", raw, re.I) else "unavailable", "models": []}
            # OpenCode emits provider/model; agy headings and prose are not model IDs.
            pattern = r"^([\w.-]+/[\w./:-]+)\s*$" if kind == "opencode" else r"(?:^\s*[-*•]?\s*|\()(gemini-[a-z0-9.-]+|claude-[a-z0-9.-]+|gpt-[a-z0-9.-]+)(?=\s|\)|$)"
            ids = list(dict.fromkeys(re.findall(pattern, raw, re.M | re.I)))
            models = [{"id": m, "label": m, "note": ""} for m in ids[:100]]
        return {"state": "ready" if models else "unavailable", "models": models}
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return {"state": "unavailable", "models": []}
'''


def read_probe_output(raw: bytes) -> dict[str, object]:
    value: dict[str, object] = json.loads(raw)
    return value

"""本机转写和 SSH 单文件桥共用的 Codex 事件解析，只依赖标准库。"""
from typing import Any


def _codex_permission(source: dict[str, Any]) -> str:
    """优先识别只读环境。没有明确的完整访问证据时不能推断绕过沙箱。"""
    sandbox = source.get("sandbox_policy")
    mode = (sandbox.get("type") or sandbox.get("mode")) if isinstance(sandbox, dict) else sandbox
    if mode in ("read-only", "read_only"):
        return "plan"
    # 0.180 的 thread_settings 没有 sandbox_policy。只认实际的只读根目录配置。
    profile = source.get("permission_profile")
    if not mode and isinstance(profile, dict) and profile.get("type") == "managed":
        fs = profile.get("file_system")
        root = {"type": "special", "value": {"kind": "root"}}
        if isinstance(fs, dict) and fs.get("type") == "restricted" and fs.get("entries") == [{"path": root, "access": "read"}]:
            return "plan"
    policy = source.get("approval_policy")
    if policy == "never":
        if mode in ("danger-full-access", "danger_full_access"):
            return "bypass"
        return "never" if mode in ("workspace-write", "workspace_write") else "on_request"
    reviewer = source.get("approvals_reviewer") or source.get("approval_reviewer")
    if reviewer in ("auto_review", "guardian_subagent") or policy in ("auto-review", "auto_review", "approve-for-me"):
        return "auto_review"
    if policy in ("on-request", "on_request") and (mode or not profile):
        return "on_request"
    return ""


def codex_settings(payload: dict[str, Any]) -> dict[str, str]:
    """兼容 turn_context、平铺事件和 0.180 的 thread_settings 快照。"""
    source: dict[str, Any] = payload["thread_settings"] if isinstance(payload.get("thread_settings"), dict) else payload
    values: dict[str, str] = {}
    for key in ("model", "effort", "cwd"):
        val = source.get(key) or (source.get("reasoning_effort") if key == "effort" else None)
        if isinstance(val, str) and val.strip():
            values[key] = val.strip()
    tier = source.get("service_tier")
    if isinstance(tier, str) and tier in ("priority", "fast", "default", "ultrafast"):
        values["speed"] = "fast" if tier == "priority" else tier
    permission = _codex_permission(source)
    if permission:
        values["permission"] = permission
    return values

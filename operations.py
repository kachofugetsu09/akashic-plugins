"""Herdr self-CLI 与 Agent 操作镜像：与浏览器入口一一对应。"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from agent.plugin_composition import Context
from plugins.operations.contract import (
    OPERATIONS_V1,
    OperationRequest,
    OperationResult,
    OperationSpec,
    OptionSpec,
)

from .protocol import HerdrError, HerdrUnavailableError
from .service import HerdrService


def _opt_str(req: OperationRequest, key: str, default: str = "") -> str:
    val = req.args.get(key)
    return str(val).strip() if val is not None else default


def _opt_int(req: OperationRequest, key: str, default: int = 0) -> int:
    val = req.args.get(key)
    return int(val) if isinstance(val, int) and not isinstance(val, bool) else default


def _opt_maybe_int(req: OperationRequest, key: str) -> int | None:
    val = req.args.get(key)
    return int(val) if isinstance(val, int) and not isinstance(val, bool) else None


def _opt_bool(req: OperationRequest, key: str, default: bool = False) -> bool:
    val = req.args.get(key)
    return bool(val) if isinstance(val, bool) else default


def _wrap(
    summary_fn: Callable[[dict[str, Any]], str],
    fn: Callable[[OperationRequest], Awaitable[dict[str, Any]]],
) -> Callable[[OperationRequest], Awaitable[OperationResult]]:
    async def handler(req: OperationRequest) -> OperationResult:
        try:
            data = await fn(req)
            return OperationResult(True, summary_fn(data), data=data)
        except HerdrUnavailableError as exc:
            return OperationResult(False, str(exc), error_code="unavailable")
        except (HerdrError, ValueError) as exc:
            return OperationResult(False, str(exc), error_code="invalid")

    return handler


async def register_operations(ctx: Context, service: HerdrService) -> None:
    ops = ctx.require(OPERATIONS_V1)
    m_opt = OptionSpec("machine_id", "机器 ID（默认 local）", default="local")
    p_opt = OptionSpec("pane_id", "窗格 ID", required=True)

    specs: list[OperationSpec] = [
        OperationSpec(
            operation_id="herdr.fleet", path=("herdr", "fleet"), summary="列出全部机器、项目与 Agent 会话拓扑",
            options=(OptionSpec("refresh", "是否强制刷新", "bool", default=False),),
            mirrors=("http:herdr:GET /api/dashboard/herdr/fleet",),
            handler=_wrap(lambda d: f"{len(d.get('machines', []))} 台机器", lambda r: service.fleet_snapshot(refresh=_opt_bool(r, "refresh"))),
        ),
        OperationSpec(
            operation_id="herdr.models", path=("herdr", "models"), summary="实时查询目标机器上指定运行器的可用模型",
            options=(m_opt, OptionSpec("kind", "运行器（codex/agy/claude/opencode）", required=True)),
            mirrors=("http:herdr:GET /api/dashboard/herdr/models",),
            handler=_wrap(lambda d: f"模型目录状态：{d.get('state')}", lambda r: service.model_catalog(_opt_str(r, "machine_id", "local"), _opt_str(r, "kind"))),
        ),
        OperationSpec(
            operation_id="herdr.machine.upsert", path=("herdr", "machine", "upsert"), summary="新增或更新本机/SSH 远端机器配置",
            options=(
                OptionSpec("id", "机器 ID", required=True), OptionSpec("label", "展示名"),
                OptionSpec("transport", "local 或 ssh", default="ssh"), OptionSpec("ssh_target", "SSH 目标"),
                OptionSpec("session", "Herdr 会话名", default="default"),
            ),
            mirrors=("http:herdr:POST /api/dashboard/herdr/machines",),
            handler=_wrap(lambda d: f"已保存机器 {d.get('id')}", lambda r: service.upsert_machine(dict(r.args))),
        ),
        OperationSpec(
            operation_id="herdr.machine.remove", path=("herdr", "machine", "remove"), summary="移除远端机器配置",
            options=(OptionSpec("machine_id", "机器 ID", required=True),),
            mirrors=("http:herdr:DELETE /api/dashboard/herdr/machines/{machine_id}",),
            handler=_wrap(
                lambda d: f"已移除机器 {d.get('id')}",
                lambda r: _remove_machine(service, _opt_str(r, "machine_id")),
            ),
        ),
        OperationSpec(
            operation_id="herdr.dirs.list", path=("herdr", "dirs", "list"), summary="浏览机器上的子目录",
            options=(m_opt, OptionSpec("path", "基准路径", default="")),
            mirrors=("http:herdr:GET /api/dashboard/herdr/dirs",),
            handler=_wrap(lambda d: f"{d.get('path')}", lambda r: service.list_dirs(_opt_str(r, "machine_id", "local"), _opt_str(r, "path"))),
        ),
        OperationSpec(
            operation_id="herdr.dirs.mkdir", path=("herdr", "dirs", "mkdir"), summary="在机器上新建目录",
            options=(m_opt, OptionSpec("parent", "父目录", required=True), OptionSpec("name", "目录名", required=True)),
            mirrors=("http:herdr:POST /api/dashboard/herdr/dirs",),
            handler=_wrap(lambda d: f"已创建 {d.get('path')}", lambda r: service.mkdir(_opt_str(r, "machine_id", "local"), _opt_str(r, "parent"), _opt_str(r, "name"))),
        ),
        OperationSpec(
            operation_id="herdr.project.create", path=("herdr", "project", "create"), summary="在机器上为目录新建项目（workspace）",
            options=(m_opt, OptionSpec("cwd", "目录路径", required=True), OptionSpec("label", "项目展示名", default="")),
            mirrors=("http:herdr:POST /api/dashboard/herdr/projects",),
            handler=_wrap(lambda _: "已创建项目", lambda r: service.create_project(_opt_str(r, "machine_id", "local"), _opt_str(r, "cwd"), _opt_str(r, "label"))),
        ),
        OperationSpec(
            operation_id="herdr.session.create", path=("herdr", "session", "create"), summary="在项目下新建并启动 Agent 会话",
            options=(
                m_opt, OptionSpec("workspace_id", "所属 workspace ID", default=""), OptionSpec("cwd", "目录路径", default=""),
                OptionSpec("worktree_branch", "新建 worktree 分支名", default=""), OptionSpec("agent_kind", "Harness（codex/agy/claude/opencode）", default="codex"),
                OptionSpec("model", "模型标识", default=""), OptionSpec("effort", "推理强度", default=""),
                OptionSpec("speed", "Codex 速度，留空继承配置，或选 default / fast / ultrafast", default=""),
                OptionSpec("permission", "运行器原生权限模式（如 agy: default/accept_edits/plan/auto/bypass；codex: on_request/plan/auto_review/never/bypass）", default=""), OptionSpec("title", "标签标题", default=""),
                OptionSpec("prompt", "首条指令", default=""),
            ),
            mirrors=("http:herdr:POST /api/dashboard/herdr/sessions",),
            handler=_wrap(
                lambda d: f"已启动 {d.get('agent')} ({d.get('pane_id')})",
                lambda r: service.create_session(
                    machine_id=_opt_str(r, "machine_id", "local"), workspace_id=_opt_str(r, "workspace_id"),
                    cwd=_opt_str(r, "cwd"), worktree_branch=_opt_str(r, "worktree_branch"),
                    agent_kind=_opt_str(r, "agent_kind", "codex"), model=_opt_str(r, "model"),
                    effort=_opt_str(r, "effort"), speed=_opt_str(r, "speed"), permission=_opt_str(r, "permission"),
                    title=_opt_str(r, "title"), prompt=_opt_str(r, "prompt"),
                ),
            ),
        ),
        OperationSpec(
            operation_id="herdr.session.close", path=("herdr", "session", "close"), summary="关闭指定 Agent 会话窗格",
            options=(m_opt, p_opt),
            mirrors=("http:herdr:DELETE /api/dashboard/herdr/sessions",),
            handler=_wrap(lambda _: "已关闭会话", lambda r: service.close_session(_opt_str(r, "machine_id", "local"), _opt_str(r, "pane_id"))),
        ),
        OperationSpec(
            operation_id="herdr.chat", path=("herdr", "chat"), summary="增量读取 Agent 会话的结构化对话流与审批卡片",
            options=(m_opt, p_opt, OptionSpec("offset", "字节偏移", "int", default=0)),
            mirrors=("http:herdr:GET /api/dashboard/herdr/chat",),
            handler=_wrap(lambda d: f"{len(d.get('items', []))} 条增量项", lambda r: service.get_chat(_opt_str(r, "machine_id", "local"), _opt_str(r, "pane_id"), from_offset=_opt_int(r, "offset"))),
        ),
        OperationSpec(
            operation_id="herdr.screen", path=("herdr", "screen"), summary="读取窗格近期原始屏幕文本（支持 text / ansi）",
            options=(
                m_opt,
                p_opt,
                OptionSpec("lines", "行数（10..500）", "int", default=120),
                OptionSpec("fmt", "输出格式（text 或 ansi）", default="text"),
            ),
            mirrors=("http:herdr:GET /api/dashboard/herdr/screen",),
            handler=_wrap(
                lambda _: "已读取原始屏幕",
                lambda r: service.read_screen(
                    _opt_str(r, "machine_id", "local"),
                    _opt_str(r, "pane_id"),
                    lines=max(10, min(500, _opt_int(r, "lines", 120))),
                    fmt=_opt_str(r, "fmt", "text"),
                ),
            ),
        ),
        OperationSpec(
            operation_id="herdr.session.model", path=("herdr", "session", "model"), summary="选择空闲 Codex 会话接下来使用的模型（不修改默认设置）",
            options=(m_opt, p_opt, OptionSpec("model", "模型 ID", required=True), OptionSpec("effort", "推理强度", default="")),
            mirrors=("http:herdr:POST /api/dashboard/herdr/session-model",),
            handler=_wrap(lambda d: f"当前会话已切换到 {d['model']} ({d['effort']})", lambda r: service.set_session_model(
                _opt_str(r, "machine_id", "local"), _opt_str(r, "pane_id"), _opt_str(r, "model"), _opt_str(r, "effort"),
            )),
        ),
        OperationSpec(
            operation_id="herdr.prompt", path=("herdr", "prompt"), summary="向正在运行的 Agent 会话发送新消息",
            options=(m_opt, p_opt, OptionSpec("text", "消息内容", required=True)),
            mirrors=("http:herdr:POST /api/dashboard/herdr/prompt",),
            handler=_wrap(lambda _: "已发送指令", lambda r: service.send_prompt(_opt_str(r, "machine_id", "local"), _opt_str(r, "pane_id"), _opt_str(r, "text"))),
        ),
        OperationSpec(
            operation_id="herdr.answer", path=("herdr", "answer"), summary="响应 blocked 状态的交互审批卡片",
            options=(
                m_opt, p_opt, OptionSpec("option", "选项编号（1-based）", "int"),
                OptionSpec("options", "多选题最终勾选的编号，以逗号分隔，需附题目指纹"),
                OptionSpec("text", "补充文本", default=""), OptionSpec("cancel", "是否取消", "bool", default=False),
                OptionSpec("expected_fingerprint", "审批问题指纹（防止过期误确认）", default=""),
            ),
            mirrors=("http:herdr:POST /api/dashboard/herdr/answer",),
            handler=_wrap(
                lambda _: "已提交确认",
                lambda r: service.answer_blocked(
                    _opt_str(r, "machine_id", "local"), _opt_str(r, "pane_id"),
                    option=_opt_maybe_int(r, "option"),
                    options=[int(n) for n in _opt_str(r, "options").split(",")] if _opt_str(r, "options") else None,
                    text=_opt_str(r, "text") or None, cancel=_opt_bool(r, "cancel"),
                    expected_fingerprint=_opt_str(r, "expected_fingerprint"),
                ),
            ),
        ),
        OperationSpec(
            operation_id="herdr.keys", path=("herdr", "keys"), summary="向窗格发送控制按键（如 ctrl+c / esc）",
            options=(m_opt, p_opt, OptionSpec("keys", "以逗号分隔的按键列表", required=True)),
            mirrors=("http:herdr:POST /api/dashboard/herdr/keys",),
            handler=_wrap(
                lambda _: "已发送按键",
                lambda r: service.send_keys(
                    _opt_str(r, "machine_id", "local"), _opt_str(r, "pane_id"),
                    [k.strip() for k in _opt_str(r, "keys").split(",") if k.strip()],
                ),
            ),
        ),
        OperationSpec(
            operation_id="herdr.commands", path=("herdr", "commands"), summary="列出指定运行器的斜杠命令与技能目录",
            options=(
                m_opt,
                OptionSpec("agent", "运行器（codex/agy/claude）", default="codex"),
                OptionSpec("cwd", "项目目录路径", default=""),
                OptionSpec("kind", "slash 或 skill", default="slash"),
            ),
            mirrors=("http:herdr:GET /api/dashboard/herdr/commands",),
            handler=_wrap(
                lambda d: f"{len(d.get('items', []))} 条命令/技能",
                lambda r: service.list_commands(
                    _opt_str(r, "machine_id", "local"),
                    _opt_str(r, "agent", "codex"),
                    cwd=_opt_str(r, "cwd"),
                    kind=_opt_str(r, "kind", "slash"),
                ),
            ),
        ),
        OperationSpec(
            operation_id="herdr.files", path=("herdr", "files"), summary="列出或筛选工作区内的文件列表",
            options=(m_opt, OptionSpec("cwd", "目录路径", default=""), OptionSpec("q", "过滤关键词", default="")),
            mirrors=("http:herdr:GET /api/dashboard/herdr/files",),
            handler=_wrap(
                lambda d: f"{len(d.get('files', []))} 个文件",
                lambda r: service.list_files(_opt_str(r, "machine_id", "local"), _opt_str(r, "cwd"), query=_opt_str(r, "q")),
            ),
        ),
        OperationSpec(
            operation_id="herdr.search", path=("herdr", "search"), summary="按标题或正文检索跨机器 Herdr 会话",
            options=(OptionSpec("q", "检索关键词", default=""),),
            mirrors=("http:herdr:GET /api/dashboard/herdr/search",),
            handler=_wrap(lambda d: f"命中 {len(d.get('hits', []))} 条会话", lambda r: service.search_sessions(_opt_str(r, "q"))),
        ),
        OperationSpec(
            operation_id="herdr.prs", path=("herdr", "prs"), summary="查询指定项目目录关联的 GitHub Pull Requests",
            options=(m_opt, OptionSpec("cwd", "目录路径", default="")),
            mirrors=("http:herdr:GET /api/dashboard/herdr/prs",),
            handler=_wrap(
                lambda d: f"{len(d.get('prs', []))} 个 PR",
                lambda r: service.list_prs(_opt_str(r, "machine_id", "local"), _opt_str(r, "cwd")),
            ),
        ),
        OperationSpec(
            operation_id="herdr.session.pin", path=("herdr", "session", "pin"), summary="置顶或取消置顶指定 Herdr 会话",
            options=(m_opt, p_opt, OptionSpec("pinned", "是否置顶", "bool", default=True)),
            mirrors=("http:herdr:POST /api/dashboard/herdr/pins",),
            handler=_wrap(
                lambda d: "已更新置顶状态" if d.get("ok") else "更新失败",
                lambda r: _sync_call(lambda: service.set_pin(_opt_str(r, "machine_id", "local"), _opt_str(r, "pane_id"), _opt_bool(r, "pinned", True))),
            ),
        ),
        OperationSpec(
            operation_id="herdr.session.mute", path=("herdr", "session", "mute"), summary="静音或取消静音指定 Herdr 会话提醒",
            options=(m_opt, p_opt, OptionSpec("muted", "是否静音", "bool", default=True)),
            mirrors=("http:herdr:POST /api/dashboard/herdr/mutes",),
            handler=_wrap(
                lambda d: "已更新静音状态" if d.get("ok") else "更新失败",
                lambda r: _sync_call(lambda: service.set_mute(_opt_str(r, "machine_id", "local"), _opt_str(r, "pane_id"), _opt_bool(r, "muted", True))),
            ),
        ),
        OperationSpec(
            operation_id="herdr.session.rename", path=("herdr", "session", "rename"), summary="重命名 Herdr 会话展示标题",
            options=(m_opt, p_opt, OptionSpec("title", "新标题（留空恢复默认）", default="")),
            mirrors=("http:herdr:POST /api/dashboard/herdr/rename",),
            handler=_wrap(
                lambda _: "已更新会话标题",
                lambda r: _sync_call(lambda: service.rename_session(_opt_str(r, "machine_id", "local"), _opt_str(r, "pane_id"), _opt_str(r, "title"))),
            ),
        ),
        OperationSpec(
            operation_id="herdr.archive.list", path=("herdr", "archive", "list"), summary="列出已归档的 Herdr 会话",
            options=(),
            mirrors=("http:herdr:GET /api/dashboard/herdr/archive",),
            handler=_wrap(lambda d: f"{len(d.get('items', []))} 条归档会话", lambda _: _sync_call(service.list_archived)),
        ),
        OperationSpec(
            operation_id="herdr.archive.set", path=("herdr", "archive", "set"), summary="归档或还原指定 Herdr 会话",
            options=(m_opt, p_opt, OptionSpec("archived", "是否归档", "bool", default=True)),
            mirrors=("http:herdr:POST /api/dashboard/herdr/archive",),
            handler=_wrap(
                lambda _: "已更新归档状态",
                lambda r: _sync_call(lambda: service.archive_session(_opt_str(r, "machine_id", "local"), _opt_str(r, "pane_id"), _opt_bool(r, "archived", True))),
            ),
        ),
        OperationSpec(
            operation_id="herdr.session.restart", path=("herdr", "session", "restart"), summary="在原窗格重启并续接 Agent 会话",
            options=(m_opt, p_opt, OptionSpec("speed", "仅 Codex，重启本次会话选择 default、fast 或 ultrafast", default="")),
            mirrors=("http:herdr:POST /api/dashboard/herdr/restart",),
            handler=_wrap(
                lambda d: "已重启会话" if d["resumed"] else "已是所选速度，未重启",
                lambda r: service.restart_session(
                    _opt_str(r, "machine_id", "local"), _opt_str(r, "pane_id"), speed=_opt_str(r, "speed"),
                ),
            ),
        ),
        OperationSpec(
            operation_id="herdr.session.compact", path=("herdr", "session", "compact"), summary="向空闲 Agent 会话发送上下文压缩指令（/compact）",
            options=(m_opt, p_opt),
            mirrors=("http:herdr:POST /api/dashboard/herdr/compact",),
            handler=_wrap(lambda _: "已触发上下文压缩", lambda r: service.compact_session(_opt_str(r, "machine_id", "local"), _opt_str(r, "pane_id"))),
        ),
        OperationSpec(
            operation_id="herdr.session.permission", path=("herdr", "session", "permission"), summary="按运行器原生模式切换指定 Agent 会话的审批策略（空闲时原位续接生效，运行中排队）",
            options=(
                m_opt,
                p_opt,
                OptionSpec("permission", "目标权限模式 ID（按运行器定义）", required=True),
                OptionSpec("queue_if_busy", "运行中是否自动排队等待本轮结束", "bool", default=True),
            ),
            mirrors=("http:herdr:POST /api/dashboard/herdr/permission-mode",),
            handler=_wrap(
                lambda d: (
                    f"已预约切换审批模式为 {d.get('permission')}"
                    if d.get("queued")
                    else (
                        f"已切换审批模式为 {d.get('permission')}"
                        if d.get("applied")
                        else str(d.get("note") or f"未切换，仍保持 {d.get('permission')}")
                    )
                ),
                lambda r: service.set_permission_mode(
                    _opt_str(r, "machine_id", "local"),
                    _opt_str(r, "pane_id"),
                    _opt_str(r, "permission"),
                    queue_if_busy=_opt_bool(r, "queue_if_busy", True),
                ),
            ),
        ),
        OperationSpec(
            operation_id="herdr.workspace.tree", path=("herdr", "workspace", "tree"), summary="懒加载浏览本机或 SSH 远端工作区的目录内容",
            options=(
                m_opt,
                OptionSpec("cwd", "工作区根目录", required=True),
                OptionSpec("dir", "相对子目录路径", default=""),
                OptionSpec("hidden", "是否显示隐藏文件", "bool", default=False),
            ),
            mirrors=("http:herdr:GET /api/dashboard/herdr/workspace/tree",),
            handler=_wrap(
                lambda d: f"{len(d.get('entries', []))} 项",
                lambda r: service.browse_workspace(
                    _opt_str(r, "machine_id", "local"),
                    _opt_str(r, "cwd"),
                    rel_dir=_opt_str(r, "dir"),
                    show_hidden=_opt_bool(r, "hidden"),
                ),
            ),
        ),
        OperationSpec(
            operation_id="herdr.workspace.file", path=("herdr", "workspace", "file"), summary="读取本机或 SSH 远端工作区内的文件内容用于预览（可选按提交哈希读取历史版本）",
            options=(
                m_opt,
                OptionSpec("cwd", "工作区根目录", required=True),
                OptionSpec("path", "相对文件路径", required=True),
                OptionSpec("max_bytes", "最大读取字节数", "int", default=262144),
                OptionSpec("commit", "可选提交哈希（留空读取工作树）", default=""),
            ),
            mirrors=("http:herdr:GET /api/dashboard/herdr/workspace/file",),
            handler=_wrap(
                lambda d: f"{d.get('path')} ({d.get('size')} B)",
                lambda r: service.read_workspace_file(
                    _opt_str(r, "machine_id", "local"),
                    _opt_str(r, "cwd"),
                    _opt_str(r, "path"),
                    max_bytes=max(4096, min(1048576, _opt_int(r, "max_bytes", 262144))),
                    commit=_opt_str(r, "commit"),
                ),
            ),
        ),
        OperationSpec(
            operation_id="herdr.workspace.git_status", path=("herdr", "workspace", "git-status"), summary="查询本机或 SSH 远端工作区的 Git 分支、变更文件与近期提交",
            options=(
                m_opt,
                OptionSpec("cwd", "工作区根目录", required=True),
                OptionSpec("scope", "范围：wt（未提交）或 commit:<sha>", default="wt"),
            ),
            mirrors=("http:herdr:GET /api/dashboard/herdr/workspace/git-status",),
            handler=_wrap(
                lambda d: f"{len(d.get('files', []))} 个变更文件",
                lambda r: service.git_status(_opt_str(r, "machine_id", "local"), _opt_str(r, "cwd"), scope=_opt_str(r, "scope", "wt")),
            ),
        ),
        OperationSpec(
            operation_id="herdr.workspace.git_diff", path=("herdr", "workspace", "git-diff"), summary="读取本机或 SSH 远端工作区指定文件或提交的 Unified Diff",
            options=(
                m_opt,
                OptionSpec("cwd", "工作区根目录", required=True),
                OptionSpec("path", "相对文件路径", default=""),
                OptionSpec("commit", "提交哈希（留空表示未提交改动）", default=""),
            ),
            mirrors=("http:herdr:GET /api/dashboard/herdr/workspace/git-diff",),
            handler=_wrap(
                lambda d: f"已读取 {d.get('path') or d.get('commit') or '工作区'} Diff",
                lambda r: service.git_diff(
                    _opt_str(r, "machine_id", "local"),
                    _opt_str(r, "cwd"),
                    path=_opt_str(r, "path"),
                    commit=_opt_str(r, "commit"),
                ),
            ),
        ),
        OperationSpec(
            operation_id="herdr.terminal.create", path=("herdr", "terminal", "create"), summary="在本机或 SSH 远端工作区新建独立 Shell 终端窗格",
            options=(
                m_opt,
                OptionSpec("workspace_id", "所属 workspace ID", default=""),
                OptionSpec("cwd", "初始目录路径", default=""),
                OptionSpec("label", "终端标题", default=""),
            ),
            mirrors=("http:herdr:POST /api/dashboard/herdr/terminal/create",),
            handler=_wrap(
                lambda d: f"已新建终端 {d.get('pane_id')}",
                lambda r: service.create_shell_pane(
                    _opt_str(r, "machine_id", "local"),
                    workspace_id=_opt_str(r, "workspace_id"),
                    cwd=_opt_str(r, "cwd"),
                    label=_opt_str(r, "label"),
                ),
            ),
        ),
        OperationSpec(
            operation_id="herdr.terminal.input", path=("herdr", "terminal", "input"), summary="向指定终端窗格发送命令行文本与回车",
            options=(
                m_opt,
                p_opt,
                OptionSpec("text", "发送内容", default=""),
                OptionSpec("enter", "是否附加回车", "bool", default=True),
            ),
            mirrors=("http:herdr:POST /api/dashboard/herdr/terminal/input",),
            handler=_wrap(
                lambda _: "已发送终端输入",
                lambda r: service.send_terminal_input(
                    _opt_str(r, "machine_id", "local"),
                    _opt_str(r, "pane_id"),
                    _opt_str(r, "text"),
                    enter=_opt_bool(r, "enter", True),
                ),
            ),
        ),
        OperationSpec(
            operation_id="herdr.capabilities", path=("herdr", "capabilities"), summary="查询当前 Herdr 是否已挂载 visuals 与 design 插件能力",
            options=(),
            mirrors=("http:herdr:GET /api/dashboard/herdr/capabilities",),
            handler=_wrap(
                lambda d: f"visuals={d.get('visuals')}, design={d.get('design')}",
                lambda _: _sync_call(lambda: dict(service.capabilities())),
            ),
        ),
        OperationSpec(
            operation_id="herdr.visual.get", path=("herdr", "visual", "get"), summary="读取 Herdr 会话中渲染保存的可视化文档与元数据",
            options=(OptionSpec("visual_id", "可视化文档 ID（16 位十六进制）", required=True),),
            mirrors=("http:herdr:GET /api/dashboard/herdr/visuals/{visual_id}",),
            handler=_wrap(
                lambda d: f"已读取可视化《{d.get('title') or d.get('id')}》",
                lambda r: _sync_call(lambda: service.read_visual(_opt_str(r, "visual_id"))),
            ),
        ),
        OperationSpec(
            operation_id="herdr.design.publish_html", path=("herdr", "design", "publish-html"), summary="将本机或远端工作区 HTML 原型发布到当前 Herdr 会话的设计画布",
            options=(
                m_opt,
                p_opt,
                OptionSpec("cwd", "工作区根目录", required=True),
                OptionSpec("path", "工作区内相对 HTML 路径", required=True),
                OptionSpec("title", "设计文档标题（可选）", default=""),
                OptionSpec("import_layers", "是否同时导入可编辑矢量图层", "bool", default=False),
            ),
            mirrors=("http:herdr:POST /api/dashboard/herdr/design/publish-html",),
            handler=_wrap(
                lambda d: f"已发布到设计画布（{d.get('design_session')}）",
                lambda r: service.publish_workspace_html_to_design(
                    _opt_str(r, "machine_id", "local"),
                    _opt_str(r, "pane_id"),
                    _opt_str(r, "cwd"),
                    _opt_str(r, "path"),
                    title=_opt_str(r, "title"),
                    import_layers=_opt_bool(r, "import_layers", False),
                ),
            ),
        ),
    ]
    for spec in specs:
        _ = await ops.register(ctx, spec)


async def _sync_call(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    return fn()


async def _remove_machine(service: HerdrService, machine_id: str) -> dict[str, Any]:
    await service.remove_machine(machine_id)
    return {"ok": True, "id": machine_id}

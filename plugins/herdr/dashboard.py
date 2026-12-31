"""Herdr 浏览器入口：提供多机器拓扑、目录/项目、会话控制、增量对话流、审批、图片传输与实时事件推送。"""
from __future__ import annotations

import asyncio
from contextlib import suppress
import json
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from starlette.websockets import WebSocketState

from agent.plugin_composition import DashboardContext

from .contract import HERDR_SERVICE
from .protocol import HerdrError, HerdrUnavailableError
from .service import HerdrService, MAX_UPLOAD_BYTES

inject = (HERDR_SERVICE,)


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, HerdrUnavailableError):
        return HTTPException(503, str(exc))
    if isinstance(exc, HerdrError):
        code_map = {
            "not_found": 404,
            "pane_not_found": 404,
            "forbidden": 403,
            "unsupported_media_type": 415,
            "too_large": 413,
            "busy": 429,
            "bad_request": 400,
            "bad_answer": 400,
            "conflict": 409,
            "no_prompt": 409,
            "stale_prompt": 409,
            "model_switch_unavailable": 409,
            "agent_busy": 409,
            "input_in_use": 409,
            "pane_changed": 409,
            "invalid_machine": 400,
            "partial_send": 502,
        }
        return HTTPException(code_map.get(exc.code, 502), str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(400, str(exc))
    return HTTPException(500, str(exc))


def _parse_bool(value: Any, *, default: bool = False, field: str = "flag") -> bool:
    """严格解析 JSON 布尔字段，避免字符串 'false' 被 Python bool() 误判为 True。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "1", "yes", "on"}:
            return True
        if low in {"false", "0", "no", "off"}:
            return False
    raise ValueError(f"字段 {field} 必须是布尔值")


def register(app: FastAPI, context: DashboardContext) -> None:
    def svc() -> HerdrService:
        return context.require(HERDR_SERVICE)

    @app.get("/api/dashboard/herdr/fleet")
    async def get_fleet(refresh: bool = Query(default=False)) -> dict[str, Any]:
        try:
            return await svc().fleet_snapshot(refresh=refresh)
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.get("/api/dashboard/herdr/capabilities")
    async def get_capabilities() -> dict[str, bool]:
        return svc().capabilities()

    @app.get("/api/dashboard/herdr/visuals/{visual_id}")
    async def get_visual(visual_id: str) -> Response:
        try:
            payload = svc().read_visual(visual_id)
        except Exception as exc:
            raise _http_error(exc) from exc
        return Response(
            content=json.dumps(payload, ensure_ascii=False),
            media_type="application/json; charset=utf-8",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/api/dashboard/herdr/design/publish-html")
    async def publish_workspace_html(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return await svc().publish_workspace_html_to_design(
                str(payload.get("machine_id") or "local"),
                str(payload.get("pane_id") or ""),
                str(payload.get("cwd") or ""),
                str(payload.get("path") or ""),
                title=str(payload.get("title") or ""),
                import_layers=_parse_bool(payload.get("import_layers"), default=False, field="import_layers"),
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    # Herdr 专属 Design 代理路由：归属 herdr 模块，严格限定 session 前缀为 herdr:，满足 Core dashboard_host owner 校验。
    def _checked_herdr_design_session(session: str) -> str:
        cleaned = session.strip()
        if not cleaned.startswith("herdr:") or len(cleaned) > 512:
            raise HTTPException(403, "仅允许访问 Herdr 作用域内的设计文档")
        return cleaned

    def _design_bridge():
        bridge = svc().design_bridge()
        if bridge is None:
            raise HTTPException(503, "Design 插件未启用")
        return bridge

    @app.get("/api/dashboard/herdr/design/documents")
    async def herdr_design_list(session: str = Query(min_length=7, max_length=512)) -> dict[str, object]:
        sid = _checked_herdr_design_session(session)
        return {"documents": await _design_bridge().list_documents(sid)}

    @app.post("/api/dashboard/herdr/design/documents")
    async def herdr_design_create(
        session: str = Query(min_length=7, max_length=512),
        name: str = Body("", embed=True, max_length=200),
    ) -> dict[str, object]:
        sid = _checked_herdr_design_session(session)
        try:
            return await _design_bridge().create_document(sid, name)
        except Exception as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.patch("/api/dashboard/herdr/design/documents/{document}")
    async def herdr_design_rename(
        document: str,
        session: str = Query(min_length=7, max_length=512),
        name: str = Body(embed=True, max_length=200),
    ) -> dict[str, object]:
        sid = _checked_herdr_design_session(session)
        try:
            return await _design_bridge().rename_document(sid, document, name)
        except Exception as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/dashboard/herdr/design/documents/{document}")
    async def herdr_design_read(
        document: str,
        session: str = Query(min_length=7, max_length=512),
    ) -> Response:
        sid = _checked_herdr_design_session(session)
        try:
            rev, data = await _design_bridge().read_document(sid, document)
        except Exception as exc:
            raise HTTPException(404, str(exc)) from exc
        return Response(
            data,
            media_type="application/octet-stream",
            headers={"Cache-Control": "no-store", "ETag": f'"{rev}"'},
        )

    @app.get("/api/dashboard/herdr/design/documents/{document}/preview")
    async def herdr_design_preview(
        document: str,
        session: str = Query(min_length=7, max_length=512),
    ) -> Response:
        sid = _checked_herdr_design_session(session)
        try:
            page = await _design_bridge().preview_document(sid, document)
        except Exception as exc:
            raise HTTPException(404, str(exc)) from exc
        return Response(page, media_type="text/plain; charset=utf-8", headers={"Cache-Control": "no-store"})

    @app.put("/api/dashboard/herdr/design/documents/{document}")
    async def herdr_design_write(
        document: str,
        request: Request,
        session: str = Query(min_length=7, max_length=512),
        base: int = Query(ge=0),
    ) -> dict[str, object]:
        sid = _checked_herdr_design_session(session)
        data = await request.body()
        if len(data) > 64 * 1024 * 1024:
            raise HTTPException(413, "设计文档超过 64 MB")
        try:
            res = await _design_bridge().write_document(sid, document, data, base=base)
        except Exception as exc:
            raise HTTPException(404, str(exc)) from exc
        if res.get("conflict"):
            raise HTTPException(409, {"message": res.get("message"), "revision": res.get("revision")})
        doc = res.get("document")
        if not isinstance(doc, dict):
            raise HTTPException(500, "保存设计文档返回异常")
        return doc

    @app.get("/api/dashboard/herdr/design/fonts")
    async def herdr_design_font(url: str = Query(min_length=8, max_length=2048)) -> Response:
        status_code, media, data, cache_ctrl = await _design_bridge().fetch_font(url)
        return Response(data, status_code=status_code, media_type=media, headers={"Cache-Control": cache_ctrl})

    @app.websocket("/api/dashboard/herdr/design/live")
    async def herdr_design_live(socket: WebSocket, session: str = Query(min_length=7, max_length=512)) -> None:
        cleaned = session.strip()
        bridge = svc().design_bridge()
        if not cleaned.startswith("herdr:") or bridge is None:
            await socket.close(code=1008, reason="herdr design unavailable")
            return
        await bridge.serve_live(socket, cleaned)

    @app.get("/api/dashboard/herdr/models")
    async def get_models(
        machine_id: str = Query(min_length=1, max_length=64),
        kind: str = Query(min_length=1, max_length=24),
        refresh: bool = Query(default=False),
    ) -> dict[str, object]:
        try:
            return await svc().model_catalog(machine_id, kind, refresh=refresh)
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/machines")
    async def upsert_machine(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return await svc().upsert_machine(payload)
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.delete("/api/dashboard/herdr/machines/{machine_id}")
    async def delete_machine(machine_id: str) -> dict[str, Any]:
        try:
            await svc().remove_machine(machine_id)
            return {"ok": True, "id": machine_id}
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.get("/api/dashboard/herdr/dirs")
    async def list_dirs(
        machine_id: str = Query(default="local", min_length=1, max_length=64),
        path: str = Query(default="", max_length=1024),
    ) -> dict[str, Any]:
        try:
            return await svc().list_dirs(machine_id, path)
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/dirs")
    async def create_dir(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return await svc().mkdir(
                str(payload.get("machine_id") or "local"),
                str(payload.get("parent") or ""),
                str(payload.get("name") or ""),
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/projects")
    async def create_project(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return await svc().create_project(
                str(payload.get("machine_id") or "local"),
                str(payload.get("cwd") or ""),
                str(payload.get("label") or ""),
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/sessions")
    async def create_session(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            raw_imgs = payload.get("image_paths")
            imgs = [str(x) for x in raw_imgs] if isinstance(raw_imgs, list) else None
            return await svc().create_session(
                machine_id=str(payload.get("machine_id") or "local"),
                cwd=str(payload.get("cwd") or ""),
                workspace_id=str(payload.get("workspace_id") or ""),
                worktree_branch=str(payload.get("worktree_branch") or ""),
                agent_kind=str(payload.get("agent_kind") or "codex"),
                model=str(payload.get("model") or ""),
                effort=str(payload.get("effort") or ""),
                speed=str(payload.get("speed") or ""),
                permission=str(payload.get("permission") or ""),
                title=str(payload.get("title") or ""),
                prompt=str(payload.get("prompt") or ""),
                image_paths=imgs,
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.delete("/api/dashboard/herdr/sessions")
    async def close_session(
        machine_id: str = Query(min_length=1, max_length=64),
        pane_id: str = Query(min_length=1, max_length=128),
    ) -> dict[str, Any]:
        try:
            return await svc().close_session(machine_id, pane_id)
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.get("/api/dashboard/herdr/chat")
    async def get_chat(
        machine_id: str = Query(min_length=1, max_length=64),
        pane_id: str = Query(min_length=1, max_length=128),
        offset: int = Query(default=0, ge=0),
        mode: str = Query(default="since", max_length=16),
        before: int = Query(default=-1, ge=-1),
        limit: int = Query(default=60, ge=1, le=400),
        compact: bool = False,
        cursor: str = Query(default="", max_length=64),
        expand: int = Query(default=0, ge=0),
        through: int = Query(default=0, ge=0),
        item: str = Query(default="", max_length=512),
    ) -> dict[str, Any]:
        try:
            return await svc().get_chat(
                machine_id,
                pane_id,
                from_offset=offset,
                mode=mode,
                before=before,
                limit=limit,
                compact=compact,
                cursor=cursor,
                expand=expand,
                through=through,
                detail=(offset, before, item) if item and before >= offset else None,
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.get("/api/dashboard/herdr/commands")
    async def list_commands(
        machine_id: str = Query(default="local", min_length=1, max_length=64),
        agent: str = Query(default="codex", max_length=24),
        cwd: str = Query(default="", max_length=1024),
        kind: str = Query(default="slash", max_length=16),
    ) -> dict[str, Any]:
        try:
            return await svc().list_commands(machine_id, agent, cwd=cwd, kind=kind)
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.get("/api/dashboard/herdr/files")
    async def list_files(
        machine_id: str = Query(default="local", min_length=1, max_length=64),
        cwd: str = Query(default="", max_length=1024),
        q: str = Query(default="", max_length=256),
    ) -> dict[str, Any]:
        try:
            return await svc().list_files(machine_id, cwd, query=q)
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.get("/api/dashboard/herdr/search")
    async def search_sessions(q: str = Query(default="", max_length=256)) -> dict[str, Any]:
        try:
            return await svc().search_sessions(q)
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.get("/api/dashboard/herdr/prs")
    async def list_prs(
        machine_id: str = Query(default="local", min_length=1, max_length=64),
        cwd: str = Query(default="", max_length=1024),
    ) -> dict[str, Any]:
        try:
            return await svc().list_prs(machine_id, cwd)
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/pins")
    async def set_pin(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return svc().set_pin(
                str(payload.get("machine_id") or "local"),
                str(payload.get("pane_id") or ""),
                bool(payload.get("pinned", True)),
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/mutes")
    async def set_mute(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return svc().set_mute(
                str(payload.get("machine_id") or "local"),
                str(payload.get("pane_id") or ""),
                bool(payload.get("muted", True)),
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/rename")
    async def rename_session(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return svc().rename_session(
                str(payload.get("machine_id") or "local"),
                str(payload.get("pane_id") or ""),
                str(payload.get("title") or ""),
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.get("/api/dashboard/herdr/archive")
    async def list_archived() -> dict[str, Any]:
        try:
            return svc().list_archived()
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/archive")
    async def archive_session(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return svc().archive_session(
                str(payload.get("machine_id") or "local"),
                str(payload.get("pane_id") or ""),
                bool(payload.get("archived", True)),
                meta=payload.get("meta") if isinstance(payload.get("meta"), dict) else None,
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/restart")
    async def restart_session(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return await svc().restart_session(
                str(payload.get("machine_id") or "local"),
                str(payload.get("pane_id") or ""),
                speed=str(payload.get("speed") or ""),
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/compact")
    async def compact_session(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return await svc().compact_session(
                str(payload.get("machine_id") or "local"),
                str(payload.get("pane_id") or ""),
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/permission-mode")
    async def set_permission_mode(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return await svc().set_permission_mode(
                str(payload.get("machine_id") or "local"),
                str(payload.get("pane_id") or ""),
                str(payload.get("permission") or ""),
                queue_if_busy=_parse_bool(payload.get("queue_if_busy"), default=True, field="queue_if_busy"),
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.get("/api/dashboard/herdr/workspace/tree")
    async def workspace_tree(
        machine_id: str = Query(default="local", min_length=1, max_length=64),
        cwd: str = Query(min_length=1, max_length=1024),
        dir: str = Query(default="", max_length=1024),
        hidden: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            return await svc().browse_workspace(machine_id, cwd, rel_dir=dir, show_hidden=hidden)
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.get("/api/dashboard/herdr/workspace/file")
    async def workspace_file(
        machine_id: str = Query(default="local", min_length=1, max_length=64),
        cwd: str = Query(min_length=1, max_length=1024),
        path: str = Query(min_length=1, max_length=1024),
        max_bytes: int = Query(default=262_144, ge=4096, le=1_048_576),
        commit: str = Query(default="", max_length=64),
    ) -> dict[str, Any]:
        try:
            return await svc().read_workspace_file(machine_id, cwd, path, max_bytes=max_bytes, commit=commit)
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.get("/api/dashboard/herdr/workspace/raw")
    async def workspace_raw(
        machine_id: str = Query(default="local", min_length=1, max_length=64),
        cwd: str = Query(min_length=1, max_length=1024),
        path: str = Query(min_length=1, max_length=1024),
    ) -> Response:
        try:
            raw, media = await svc().read_workspace_binary(machine_id, cwd, path)
            return Response(content=raw, media_type=media, headers={"Cache-Control": "no-store"})
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.get("/api/dashboard/herdr/workspace/git-status")
    async def workspace_git_status(
        machine_id: str = Query(default="local", min_length=1, max_length=64),
        cwd: str = Query(min_length=1, max_length=1024),
        scope: str = Query(default="wt", max_length=80),
    ) -> dict[str, Any]:
        try:
            return await svc().git_status(machine_id, cwd, scope=scope)
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.get("/api/dashboard/herdr/workspace/git-diff")
    async def workspace_git_diff(
        machine_id: str = Query(default="local", min_length=1, max_length=64),
        cwd: str = Query(min_length=1, max_length=1024),
        path: str = Query(default="", max_length=1024),
        commit: str = Query(default="", max_length=64),
    ) -> dict[str, Any]:
        try:
            return await svc().git_diff(machine_id, cwd, path=path, commit=commit)
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/terminal/create")
    async def create_shell_pane(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return await svc().create_shell_pane(
                str(payload.get("machine_id") or "local"),
                workspace_id=str(payload.get("workspace_id") or ""),
                cwd=str(payload.get("cwd") or ""),
                label=str(payload.get("label") or ""),
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/terminal/input")
    async def send_terminal_input(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return await svc().send_terminal_input(
                str(payload.get("machine_id") or "local"),
                str(payload.get("pane_id") or ""),
                str(payload.get("text") or ""),
                enter=_parse_bool(payload.get("enter"), default=True, field="enter"),
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.get("/api/dashboard/herdr/screen")
    async def get_screen(
        machine_id: str = Query(min_length=1, max_length=64),
        pane_id: str = Query(min_length=1, max_length=128),
        lines: int = Query(default=120, ge=10, le=500),
        fmt: str = Query(default="text", max_length=8),
    ) -> dict[str, Any]:
        try:
            clean_fmt = fmt.strip().lower()
            if clean_fmt not in {"text", "ansi"}:
                raise ValueError("fmt 仅支持 text 或 ansi")
            return await svc().read_screen(machine_id, pane_id, lines=lines, fmt=clean_fmt)
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/session-model")
    async def set_session_model(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return await svc().set_session_model(
                str(payload.get("machine_id") or "local"), str(payload.get("pane_id") or ""),
                str(payload.get("model") or ""), str(payload.get("effort") or ""),
                queue_if_busy=_parse_bool(payload.get("queue_if_busy"), default=True, field="queue_if_busy"),
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/prompt")
    async def send_prompt(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            raw_imgs = payload.get("image_paths")
            imgs = [str(x) for x in raw_imgs] if isinstance(raw_imgs, list) else None
            return await svc().send_prompt(
                str(payload.get("machine_id") or "local"),
                str(payload.get("pane_id") or ""),
                str(payload.get("text") or ""),
                image_paths=imgs,
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/answer")
    async def answer_blocked(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            raw_opt = payload.get("option")
            opt: int | None = None
            if raw_opt is not None:
                if isinstance(raw_opt, bool) or not (isinstance(raw_opt, int) or (isinstance(raw_opt, str) and raw_opt.isdigit())):
                    raise HerdrError("bad_answer", "option 必须为正整数")
                opt = int(raw_opt)
            raw_text = payload.get("text")
            txt = str(raw_text) if isinstance(raw_text, str) else None
            selected: list[int] | None = payload.get("options")
            if selected is not None and (not isinstance(selected, list) or any(type(i) is not int for i in selected)):
                raise HerdrError("bad_answer", "options 必须为选项编号列表")
            return await svc().answer_blocked(
                str(payload.get("machine_id") or "local"),
                str(payload.get("pane_id") or ""),
                option=opt,
                options=selected,
                text=txt,
                cancel=_parse_bool(payload.get("cancel"), field="cancel"),
                expected_fingerprint=str(payload.get("expected_fingerprint") or ""),
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/keys")
    async def send_keys(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            raw_keys = payload.get("keys")
            keys = [str(k) for k in raw_keys] if isinstance(raw_keys, list) else []
            if not keys:
                raise HerdrError("bad_request", "keys 不能为空")
            return await svc().send_keys(
                str(payload.get("machine_id") or "local"),
                str(payload.get("pane_id") or ""),
                keys,
            )
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/upload")
    async def upload_image(
        request: Request,
        machine_id: str = Query(default="local", min_length=1, max_length=64),
        filename: str = Query(default="image.png", min_length=1, max_length=256),
    ) -> dict[str, Any]:
        try:
            buf = bytearray()
            async for chunk in request.stream():
                buf.extend(chunk)
                if len(buf) > MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "图片超过 20 MB 上限")
            return await svc().upload_image(machine_id, filename, bytes(buf))
        except HTTPException:
            raise
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.get("/api/dashboard/herdr/file")
    async def read_file(
        machine_id: str = Query(default="local", min_length=1, max_length=64),
        path: str = Query(min_length=1, max_length=1024),
    ) -> Response:
        try:
            raw, media = await svc().read_image(machine_id, path)
            return Response(content=raw, media_type=media, headers={"Cache-Control": "private, max-age=300"})
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.websocket("/api/dashboard/herdr/chat-ws")
    async def chat_stream_ws(
        socket: WebSocket,
        machine_id: str = Query(min_length=1, max_length=64),
        pane_id: str = Query(min_length=1, max_length=128),
        from_offset: int = Query(default=0, ge=0),
        compact: bool = False,
        cursor: str = Query(default="", max_length=64),
    ) -> None:
        """单会话专用字节偏移增量流（每 400ms 仅推新增行与状态/审批差异，避免全量轮询跳动）。"""
        await socket.accept()
        service = svc()
        cur_offset = from_offset
        last_sig = ""
        last_tp: str | None = None

        async def wait_closed() -> None:
            while (await socket.receive())["type"] != "websocket.disconnect":
                pass

        closed = asyncio.create_task(wait_closed())
        try:
            while not closed.done():
                try:
                    res = await service.get_chat(machine_id, pane_id, from_offset=cur_offset, mode="since", compact=compact, cursor=cursor)
                except HerdrError as exc:
                    if exc.code in {"pane_not_found", "not_found", "too_large"}:
                        await socket.send_text(json.dumps({"type": "closed", "message": str(exc)}, ensure_ascii=False))
                        break
                    await asyncio.wait({closed}, timeout=1.0)
                    continue
                tp = res.get("transcript_path")
                if tp and last_tp and tp != last_tp and not res.get("reset"):
                    res = await service.get_chat(machine_id, pane_id, mode="tail", limit=60, compact=compact)
                    res["reset"] = True
                if tp:
                    last_tp = str(tp)
                next_off = int(res.get("offset", cur_offset))
                cursor = res.get("cursor", "")
                sig = json.dumps(
                    {
                        "status": res.get("status"),
                        "approval": (res.get("approval") or {}).get("fingerprint") if isinstance(res.get("approval"), dict) else None,
                        "settings": res.get("settings"),
                        "pending_model": res.get("pending_model"),
                        "pending_permission": res.get("pending_permission"),
                        "tp": res.get("transcript_path"),
                    },
                    sort_keys=True,
                    ensure_ascii=False,
                )
                advanced = next_off > cur_offset
                if res.get("reset") or res.get("items") or sig != last_sig or next_off != cur_offset:
                    cur_offset = next_off
                    last_sig = sig
                    await socket.send_text(json.dumps({"type": "delta", **res}, ensure_ascii=False))
                st = str(res.get("status") or "")
                delay = 0.45 if st == "working" else (1.0 if st == "blocked" else 2.5)
                # Drain complete backlog immediately. A partial final line must not spin.
                if advanced and next_off < res["size"]:
                    await asyncio.sleep(0)
                else:
                    await asyncio.wait({closed}, timeout=delay)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            closed.cancel()
            with suppress(asyncio.CancelledError, WebSocketDisconnect, RuntimeError):
                await closed
            if socket.client_state is WebSocketState.CONNECTED:
                with suppress(Exception):
                    await socket.close(code=1000)

    @app.websocket("/api/dashboard/herdr/events")
    async def events_ws(socket: WebSocket) -> None:
        await socket.accept()
        service = svc()
        queue = service.subscribe_updates()
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=25.0)
                    await socket.send_text(json.dumps(event, ensure_ascii=False))
                except asyncio.TimeoutError:
                    await socket.send_text('{"type":"ping"}')
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            service.unsubscribe_updates(queue)
            if socket.client_state is WebSocketState.CONNECTED:
                with suppress(RuntimeError):
                    await socket.close(code=1000)

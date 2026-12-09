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
            "bad_request": 400,
            "bad_answer": 400,
            "no_prompt": 409,
            "stale_prompt": 409,
            "model_switch_unavailable": 409,
            "invalid_machine": 400,
        }
        return HTTPException(code_map.get(exc.code, 502), str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(400, str(exc))
    return HTTPException(500, str(exc))


def register(app: FastAPI, context: DashboardContext) -> None:
    def svc() -> HerdrService:
        return context.require(HERDR_SERVICE)

    @app.get("/api/dashboard/herdr/fleet")
    async def get_fleet(refresh: bool = Query(default=False)) -> dict[str, Any]:
        try:
            return await svc().fleet_snapshot(refresh=refresh)
        except Exception as exc:
            raise _http_error(exc) from exc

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
                permission=str(payload.get("permission") or "ask"),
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
    ) -> dict[str, Any]:
        try:
            return await svc().get_chat(machine_id, pane_id, from_offset=offset)
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.get("/api/dashboard/herdr/screen")
    async def get_screen(
        machine_id: str = Query(min_length=1, max_length=64),
        pane_id: str = Query(min_length=1, max_length=128),
        lines: int = Query(default=120, ge=10, le=500),
    ) -> dict[str, Any]:
        try:
            return await svc().read_screen(machine_id, pane_id, lines=lines)
        except Exception as exc:
            raise _http_error(exc) from exc

    @app.post("/api/dashboard/herdr/session-model")
    async def set_session_model(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return await svc().set_session_model(
                str(payload.get("machine_id") or "local"), str(payload.get("pane_id") or ""),
                str(payload.get("model") or ""), str(payload.get("effort") or ""),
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
            return await svc().answer_blocked(
                str(payload.get("machine_id") or "local"),
                str(payload.get("pane_id") or ""),
                option=opt,
                text=txt,
                cancel=bool(payload.get("cancel", False)),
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

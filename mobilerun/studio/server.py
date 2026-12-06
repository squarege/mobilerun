"""Single-process ASGI server hosting the Mobilerun Studio UI and Control Plane API.

Designed for Linux cloud sandboxes (behind WebIDE port forwarding) and local dev:
- Zero Node.js runtime dependency: serves prebuilt static React Flow assets from
  ``mobilerun/studio/static/``.
- Shares :class:`WorkflowControlPlane` with CLI commands and external Agents.
- Protects remote access with a startup token cookie / bearer header by default.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import mimetypes
import secrets
import time
import uuid
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Optional, Set

import uvicorn
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route

from mobilerun.workflow.control_plane import ControlPlaneError, WorkflowControlPlane
from mobilerun.workflow.studio_agent import StudioPatchAgent

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
AUTH_COOKIE = "mobilerun_studio_token"


class _EventHub:
    """In-memory pub/sub for SSE live updates to connected browsers."""

    def __init__(self) -> None:
        self._subscribers: Set[asyncio.Queue[Dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[Dict[str, Any]]:
        queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=64)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[Dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    def publish(self, event_type: str, payload: Dict[str, Any]) -> None:
        message = {"type": event_type, "ts": time.time(), **payload}
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                pass


class _TokenAuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, token: str):
        super().__init__(app)
        self.token = token

    def _valid(self, candidate: Optional[str]) -> bool:
        return bool(candidate) and hmac.compare_digest(candidate, self.token)

    async def dispatch(self, request: Request, call_next):
        if not self.token:
            return await call_next(request)
        path = request.url.path
        if path == "/api/health":
            return await call_next(request)

        query_token = request.query_params.get("token")
        if self._valid(query_token):
            # If opening the web UI with ?token=..., set cookie and strip token from URL
            if not path.startswith("/api/"):
                resp = RedirectResponse(url=path or "/", status_code=302)
                resp.set_cookie(AUTH_COOKIE, self.token, httponly=True, samesite="lax")
                return resp
            response = await call_next(request)
            response.set_cookie(AUTH_COOKIE, self.token, httponly=True, samesite="lax")
            return response

        auth_header = request.headers.get("authorization") or ""
        bearer = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else None
        header_token = request.headers.get("x-studio-token") or bearer
        cookie_token = request.cookies.get(AUTH_COOKIE)

        if self._valid(header_token) or self._valid(cookie_token):
            return await call_next(request)

        if path.startswith("/api/"):
            return JSONResponse(
                {"error": "UNAUTHORIZED", "message": "缺少有效的 Studio 访问令牌"},
                status_code=401,
            )
        return HTMLResponse(
            "<!doctype html><meta charset='utf-8'><title>Mobilerun Studio 登录</title>"
            "<body style='font-family:sans-serif;max-width:420px;margin:80px auto;padding:20px'>"
            "<h2>Mobilerun Studio 访问受保护</h2>"
            "<p style='color:#475569;font-size:14px'>请使用终端启动时打印的带 <code>?token=...</code> 链接打开，或在下方粘贴访问令牌：</p>"
            "<form method='get' action='/' style='display:flex;gap:8px'>"
            "<input name='token' type='password' placeholder='粘贴访问令牌' style='flex:1;padding:8px;border:1px solid #cbd5e1;border-radius:8px'/>"
            "<button type='submit' style='padding:8px 14px;background:#0284c7;color:#fff;border:none;border-radius:8px;cursor:pointer'>进入</button>"
            "</form></body>",
            status_code=401,
        )


def create_studio_app(
    root: str | Path = "workflows",
    *,
    startup_token: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    config_path: Optional[str] = None,
    agent: Optional[StudioPatchAgent] = None,
    static_dir: Optional[Path] = None,
) -> Starlette:
    """Create the ASGI Starlette application for Mobilerun Workflow Studio."""
    cp = WorkflowControlPlane(root)
    patch_agent = agent or StudioPatchAgent(
        cp, provider=provider, model=model, config_path=config_path
    )
    hub = _EventHub()
    ui_dir = static_dir or STATIC_DIR
    trials: Dict[str, Dict[str, Any]] = {}
    token = "" if startup_token == "" else (startup_token or secrets.token_urlsafe(18))

    async def _json_body(request: Request) -> Dict[str, Any]:
        try:
            body = await request.json()
        except Exception as exc:
            raise ControlPlaneError("INVALID_JSON", f"invalid JSON body: {exc}") from exc
        if not isinstance(body, dict):
            raise ControlPlaneError("INVALID_JSON", "JSON body must be an object")
        return body

    def _handle_error(exc: Exception) -> JSONResponse:
        if isinstance(exc, ControlPlaneError):
            return JSONResponse(exc.as_dict(), status_code=exc.status_code)
        if isinstance(exc, FileNotFoundError):
            return JSONResponse({"error": "NOT_FOUND", "message": str(exc)}, status_code=404)
        if isinstance(exc, ValueError):
            return JSONResponse({"error": "BAD_REQUEST", "message": str(exc)}, status_code=400)
        logger.exception("Unhandled Studio API error")
        return JSONResponse({"error": "INTERNAL_ERROR", "message": str(exc)}, status_code=500)

    async def health(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "ok": True,
                "auth_required": bool(token),
                "workflows_root": str(cp.root),
                "ui_built": (ui_dir / "index.html").is_file(),
            }
        )

    async def list_devices(request: Request) -> JSONResponse:
        return JSONResponse({"devices": await cp.list_devices()})

    async def list_workflows(request: Request) -> JSONResponse:
        try:
            return JSONResponse({"workflows": cp.list_workflows()})
        except Exception as exc:
            return _handle_error(exc)

    async def create_workflow(request: Request) -> JSONResponse:
        try:
            body = await _json_body(request)
            wf = cp.create_workflow(
                str(body.get("id") or "").strip(),
                name=body.get("name"),
                app_package=str(body.get("app_package") or "").strip(),
                steps=body.get("steps"),
                parameters=body.get("parameters"),
                capabilities=body.get("capabilities"),
                template=str(body.get("template") or "blank"),
            )
            hub.publish("workflow_updated", {"workflow_id": wf["id"], "version": wf["version"]})
            return JSONResponse(wf, status_code=201)
        except Exception as exc:
            return _handle_error(exc)

    async def get_workflow(request: Request) -> JSONResponse:
        try:
            wf_id = request.path_params["workflow_id"]
            ver_raw = request.query_params.get("version")
            version = int(ver_raw) if ver_raw is not None and ver_raw != "" else None
            return JSONResponse(cp.get_workflow(wf_id, version))
        except Exception as exc:
            return _handle_error(exc)

    async def create_draft(request: Request) -> JSONResponse:
        try:
            wf_id = request.path_params["workflow_id"]
            body = await _json_body(request) if await request.body() else {}
            src = body.get("source_version")
            wf = cp.create_draft(
                wf_id,
                source_version=int(src) if src is not None else None,
                actor=str(body.get("actor") or "tester"),
                rationale=str(body.get("rationale") or ""),
            )
            hub.publish("workflow_updated", {"workflow_id": wf_id, "version": wf["version"]})
            return JSONResponse(wf, status_code=201)
        except Exception as exc:
            return _handle_error(exc)

    async def preview_patch(request: Request) -> JSONResponse:
        try:
            wf_id = request.path_params["workflow_id"]
            version = int(request.path_params["version"])
            body = await _json_body(request)
            res = cp.preview_patch(
                wf_id,
                version,
                body.get("operations") or [],
                actor=str(body.get("actor") or "tester"),
            )
            return JSONResponse(res)
        except Exception as exc:
            return _handle_error(exc)

    async def apply_patch(request: Request) -> JSONResponse:
        try:
            wf_id = request.path_params["workflow_id"]
            version = int(request.path_params["version"])
            body = await _json_body(request)
            res = cp.apply_patch(
                wf_id,
                version,
                body.get("operations") or [],
                actor=str(body.get("actor") or "tester"),
                rationale=str(body.get("rationale") or ""),
            )
            hub.publish("workflow_updated", {"workflow_id": wf_id, "version": version})
            return JSONResponse(res)
        except Exception as exc:
            return _handle_error(exc)

    async def get_diff(request: Request) -> JSONResponse:
        try:
            wf_id = request.path_params["workflow_id"]
            version = int(request.path_params["version"])
            base_raw = request.query_params.get("base")
            base_v = int(base_raw) if base_raw else None
            return JSONResponse(cp.semantic_diff(wf_id, version, base_v))
        except Exception as exc:
            return _handle_error(exc)

    async def simulate_step(request: Request) -> JSONResponse:
        try:
            wf_id = request.path_params["workflow_id"]
            version = int(request.path_params["version"])
            body = await _json_body(request)
            step_index = int(body["step_index"])
            base_v = body.get("base_version")
            res = cp.simulate_assertion(
                wf_id,
                version,
                step_index,
                base_version=int(base_v) if base_v is not None else None,
                custom_cases=body.get("custom_cases"),
            )
            return JSONResponse(res)
        except Exception as exc:
            return _handle_error(exc)

    async def publish_version(request: Request) -> JSONResponse:
        try:
            wf_id = request.path_params["workflow_id"]
            version = int(request.path_params["version"])
            body = await _json_body(request) if await request.body() else {}
            wf = cp.publish(
                wf_id,
                version,
                review_note=str(body.get("review_note") or ""),
                actor=str(body.get("actor") or "tester"),
            )
            hub.publish("workflow_updated", {"workflow_id": wf_id, "version": version, "event": "published"})
            return JSONResponse(wf)
        except Exception as exc:
            return _handle_error(exc)

    async def rollback_version(request: Request) -> JSONResponse:
        try:
            wf_id = request.path_params["workflow_id"]
            body = await _json_body(request)
            target_v = int(body["target_version"])
            wf = cp.rollback(
                wf_id,
                target_v,
                reason=str(body.get("reason") or ""),
                actor=str(body.get("actor") or "tester"),
            )
            hub.publish("workflow_updated", {"workflow_id": wf_id, "version": target_v, "event": "rolled_back"})
            return JSONResponse(wf)
        except Exception as exc:
            return _handle_error(exc)

    async def agent_propose(request: Request) -> JSONResponse:
        try:
            wf_id = request.path_params["workflow_id"]
            version = int(request.path_params["version"])
            body = await _json_body(request)
            sel = body.get("selected_step_index")
            res = await patch_agent.propose(
                wf_id,
                version,
                str(body.get("prompt") or ""),
                selected_step_index=int(sel) if sel is not None else None,
                use_llm=bool(body.get("use_llm", True)),
            )
            return JSONResponse(res)
        except Exception as exc:
            return _handle_error(exc)

    async def start_trial(request: Request) -> JSONResponse:
        try:
            wf_id = request.path_params["workflow_id"]
            version = int(request.path_params["version"])
            body = await _json_body(request) if await request.body() else {}
            device = body.get("device") or None
            on_divergence = str(body.get("on_divergence") or "stop")
            if on_divergence not in {"stop", "recover"}:
                raise ControlPlaneError("BAD_REQUEST", "on_divergence must be 'stop' or 'recover'")
            params = body.get("params") or {}
            # Verify workflow exists & validates before spawning task
            wf = cp.get_workflow(wf_id, version)
            if not wf["validation"]["valid"]:
                raise ControlPlaneError(
                    "VALIDATION_FAILED",
                    "工作流静态校验未通过：" + "; ".join(wf["validation"]["errors"]),
                )
            trial_id = uuid.uuid4().hex[:10]
            trials[trial_id] = {
                "trial_id": trial_id,
                "workflow_id": wf_id,
                "version": version,
                "device": device,
                "status": "RUNNING",
                "started_at": time.time(),
            }
            hub.publish("trial_started", dict(trials[trial_id]))

            async def _runner() -> None:
                try:
                    result = await cp.registry.run(
                        wf_id,
                        version=version,
                        device_serial=device,
                        on_divergence=on_divergence,
                        allow_draft=True,
                        params=params,
                        provider=provider,
                        model=model,
                        config_path=config_path,
                    )
                    trials[trial_id].update(
                        {
                            "status": result.status,
                            "run_id": result.details.get("run_id"),
                            "failure_reason": result.failure_reason,
                            "result": result.as_dict(),
                            "finished_at": time.time(),
                        }
                    )
                except Exception as exc:
                    trials[trial_id].update(
                        {
                            "status": "FAILED",
                            "failure_reason": str(exc),
                            "finished_at": time.time(),
                        }
                    )
                hub.publish("trial_finished", dict(trials[trial_id]))

            asyncio.create_task(_runner())
            return JSONResponse(trials[trial_id], status_code=202)
        except Exception as exc:
            return _handle_error(exc)

    async def get_trial(request: Request) -> JSONResponse:
        trial_id = request.path_params["trial_id"]
        info = trials.get(trial_id)
        if not info:
            return JSONResponse({"error": "NOT_FOUND", "message": "trial not found"}, status_code=404)
        return JSONResponse(info)

    async def list_runs(request: Request) -> JSONResponse:
        try:
            wf_id = request.path_params["workflow_id"]
            return JSONResponse({"runs": cp.list_runs(wf_id)})
        except Exception as exc:
            return _handle_error(exc)

    async def get_run_detail(request: Request) -> JSONResponse:
        try:
            wf_id = request.path_params["workflow_id"]
            run_id = request.path_params["run_id"]
            return JSONResponse(cp.get_run_detail(wf_id, run_id))
        except Exception as exc:
            return _handle_error(exc)

    async def get_run_artifact(request: Request) -> Response:
        try:
            wf_id = request.path_params["workflow_id"]
            run_id = request.path_params["run_id"]
            rel_path = request.path_params["rel_path"]
            file_path = cp.resolve_artifact_path(wf_id, run_id, rel_path)
            media_type, _ = mimetypes.guess_type(str(file_path))
            return FileResponse(file_path, media_type=media_type or "application/octet-stream")
        except Exception as exc:
            return _handle_error(exc)

    async def events_stream(request: Request) -> StreamingResponse:
        queue = hub.subscribe()

        async def _gen() -> AsyncIterator[bytes]:
            try:
                yield b"event: ready\ndata: {}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"event: {msg['type']}\ndata: {json.dumps(msg, ensure_ascii=False)}\n\n".encode(
                            "utf-8"
                        )
                    except asyncio.TimeoutError:
                        yield b": keepalive\n\n"
            finally:
                hub.unsubscribe(queue)

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def serve_spa(request: Request) -> Response:
        rel = request.path_params.get("full_path", "").lstrip("/")
        if rel:
            candidate = (ui_dir / rel).resolve()
            if str(candidate).startswith(str(ui_dir.resolve()) + "/") and candidate.is_file():
                media_type, _ = mimetypes.guess_type(str(candidate))
                return FileResponse(candidate, media_type=media_type)
        index_html = ui_dir / "index.html"
        if index_html.is_file():
            return FileResponse(index_html, media_type="text/html")
        return HTMLResponse(
            "<!doctype html><meta charset='utf-8'><h2>Mobilerun Studio 前端尚未构建</h2>"
            "<p>请在仓库根目录运行 <code>cd studio-ui &amp;&amp; npm install &amp;&amp; npm run build</code>。</p>",
            status_code=503,
        )

    routes = [
        Route("/api/health", health, methods=["GET"]),
        Route("/api/devices", list_devices, methods=["GET"]),
        Route("/api/events", events_stream, methods=["GET"]),
        Route("/api/workflows", list_workflows, methods=["GET"]),
        Route("/api/workflows", create_workflow, methods=["POST"]),
        Route("/api/workflows/{workflow_id}", get_workflow, methods=["GET"]),
        Route("/api/workflows/{workflow_id}/drafts", create_draft, methods=["POST"]),
        Route("/api/workflows/{workflow_id}/versions/{version:int}/preview-patch", preview_patch, methods=["POST"]),
        Route("/api/workflows/{workflow_id}/versions/{version:int}/patch", apply_patch, methods=["POST"]),
        Route("/api/workflows/{workflow_id}/versions/{version:int}/diff", get_diff, methods=["GET"]),
        Route("/api/workflows/{workflow_id}/versions/{version:int}/simulate", simulate_step, methods=["POST"]),
        Route("/api/workflows/{workflow_id}/versions/{version:int}/publish", publish_version, methods=["POST"]),
        Route("/api/workflows/{workflow_id}/versions/{version:int}/agent-propose", agent_propose, methods=["POST"]),
        Route("/api/workflows/{workflow_id}/versions/{version:int}/trial", start_trial, methods=["POST"]),
        Route("/api/workflows/{workflow_id}/rollback", rollback_version, methods=["POST"]),
        Route("/api/trials/{trial_id}", get_trial, methods=["GET"]),
        Route("/api/workflows/{workflow_id}/runs", list_runs, methods=["GET"]),
        Route("/api/workflows/{workflow_id}/runs/{run_id}", get_run_detail, methods=["GET"]),
        Route("/api/workflows/{workflow_id}/runs/{run_id}/artifacts/{rel_path:path}", get_run_artifact, methods=["GET"]),
        Route("/", serve_spa, methods=["GET"]),
        Route("/{full_path:path}", serve_spa, methods=["GET"]),
    ]

    app = Starlette(routes=routes)
    app.state.startup_token = token
    app.state.control_plane = cp
    app.state.event_hub = hub
    if token:
        app.add_middleware(_TokenAuthMiddleware, token=token)
    return app


def run_studio_server(
    root: str | Path = "workflows",
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    startup_token: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    config_path: Optional[str] = None,
) -> None:
    app = create_studio_app(
        root,
        startup_token=startup_token,
        provider=provider,
        model=model,
        config_path=config_path,
    )
    resolved_token = app.state.startup_token
    display_host = "127.0.0.1" if host == "0.0.0.0" else host
    url = f"http://{display_host}:{port}/"
    if resolved_token:
        url = f"{url}?token={resolved_token}"
    print(f"🚀 Mobilerun Workflow Studio running at: {url}", flush=True)
    if host == "127.0.0.1":
        print(
            "💡 Linux 云沙箱提示：在 WebIDE（VS Code）的 Ports 面板转发该端口即可在 Windows 浏览器访问。",
            flush=True,
        )
    uvicorn.run(app, host=host, port=port, log_level="info")

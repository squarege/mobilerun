"""Single-process ASGI server hosting the Mobilerun Studio UI and Control Plane API.

Designed for Linux cloud sandboxes (behind WebIDE port forwarding) and local dev:
- Zero Node.js runtime dependency: serves the prebuilt static frontend from
  ``mobilerun/studio/static/``.
- Shares :class:`WorkflowControlPlane` with CLI commands and external Agents.
- Protects remote access with a startup token cookie / bearer header by default.
"""

from __future__ import annotations

import asyncio
import contextvars
import hmac
import json
import logging
import mimetypes
import secrets
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, Optional, Set

import uvicorn
from filelock import Timeout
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

from mobilerun.workflow.control_plane import (
    ControlPlaneError,
    WorkflowControlPlane,
    is_secret_param_name,
)
from mobilerun.workflow.scheduler import (
    DEFAULT_PROFILES_PATH,
    DEFAULT_SCHEDULES_PATH,
    ScheduleStore,
    get_timezone,
    list_safe_broker_profiles,
    load_broker_profiles,
    load_schedules_config,
    next_pending_day,
    next_scheduled_day,
    save_schedules_config,
)
from mobilerun.workflow.studio_agent import StudioPatchAgent

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
AUTH_COOKIE = "mobilerun_studio_token"
_MAX_TRIAL_LOGS = 2000
_MAX_TRIALS_RETAINED = 50
_CURRENT_TRIAL_ID: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "mobilerun_studio_trial_id", default=None
)


class _TrialLogHandler(logging.Handler):
    """Route ``mobilerun.*`` log records to the Studio trial that emitted them."""

    def __init__(
        self,
        active_trial_ids: Set[str],
        on_log: Callable[[str, str, str, str], None],
    ) -> None:
        super().__init__(level=logging.INFO)
        self._active_trial_ids = active_trial_ids
        self._on_log = on_log

    def emit(self, record: logging.LogRecord) -> None:
        trial_id = _CURRENT_TRIAL_ID.get()
        if not trial_id or trial_id not in self._active_trial_ids:
            return
        try:
            message = record.getMessage()
            if record.exc_info and record.exc_info[1] is not None:
                exc_summary = f"{type(record.exc_info[1]).__name__}: {record.exc_info[1]}"
                if exc_summary not in message:
                    message = f"{message} ({exc_summary})"
            self._on_log(trial_id, record.levelname, record.name, message)
        except Exception:
            pass


class _EventHub:
    """In-memory pub/sub for SSE live updates to connected browsers."""

    def __init__(self) -> None:
        self._subscribers: Set[asyncio.Queue[Dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[Dict[str, Any]]:
        queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=512)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[Dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    def publish(self, event_type: str, payload: Dict[str, Any]) -> None:
        message = {"type": event_type, "ts": time.time(), **payload}
        for queue in list(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                pass


class _TokenAuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, token: str):
        super().__init__(app)
        self.token = token

    def _valid(self, candidate: Optional[str]) -> bool:
        return bool(candidate) and hmac.compare_digest(candidate.encode(), self.token.encode())

    async def dispatch(self, request: Request, call_next):
        if not self.token:
            return await call_next(request)
        path = request.url.path
        root_path = request.scope.get("root_path", "").rstrip("/")
        if root_path and (path == root_path or path.startswith(root_path + "/")):
            path = path[len(root_path):] or "/"
        if path == "/api/health":
            return await call_next(request)

        if request.method == "GET" and path.endswith("/") and not path.startswith("/api/"):
            if self._valid(request.query_params.get("token")):
                response = RedirectResponse(url="./", status_code=302)
                response.set_cookie(
                    AUTH_COOKIE, self.token, httponly=True, samesite="lax",
                    secure=request.url.scheme == "https",
                    path=root_path or "/",
                )
                response.headers["Cache-Control"] = "no-store"
                response.headers["Referrer-Policy"] = "no-referrer"
                return response

        auth_header = request.headers.get("authorization") or ""
        bearer = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else None
        header_token = request.headers.get("x-studio-token") or bearer
        cookie_token = request.cookies.get(AUTH_COOKIE)

        if self._valid(header_token):
            return await call_next(request)
        if self._valid(cookie_token):
            if request.method not in {"GET", "HEAD"} and request.headers.get("sec-fetch-site") in {
                "cross-site", "same-site",
            }:
                return JSONResponse({"error": "CROSS_ORIGIN_REQUEST"}, status_code=403)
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
            "<form method='get' style='display:flex;gap:8px'>"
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
    schedules_path: str | Path = DEFAULT_SCHEDULES_PATH,
    profiles_path: Optional[str | Path] = None,
    agent: Optional[StudioPatchAgent] = None,
    static_dir: Optional[Path] = None,
) -> Starlette:
    """Create the ASGI Starlette application for Mobilerun Workflow Studio."""
    cp = WorkflowControlPlane(root)
    sched_cfg_path = Path(schedules_path)
    schedule_store = ScheduleStore(cp.root)

    def _resolve_profiles_path() -> Path:
        if profiles_path is not None:
            return Path(profiles_path)
        try:
            cfg = load_schedules_config(sched_cfg_path)
            return Path(cfg.get("profile_path") or DEFAULT_PROFILES_PATH)
        except Exception:
            return Path(DEFAULT_PROFILES_PATH)

    def _list_trial_profile_sources() -> Dict[str, list[Dict[str, Any]]]:
        raw_brokers = load_broker_profiles(_resolve_profiles_path())
        broker_items = []
        for broker_id, profile in raw_brokers.items():
            detail_parts = [
                str(profile[k])
                for k in ("stock_code", "quantity")
                if profile.get(k) not in (None, "")
            ]
            broker_items.append(
                {
                    "id": broker_id,
                    "label": str(profile.get("broker_name") or broker_id),
                    "detail": " · ".join(detail_parts),
                    "params": {
                        k: str(v)
                        for k, v in profile.items()
                        if v is not None and not is_secret_param_name(k)
                    },
                    "provided_keys": sorted({"broker_id", *profile.keys()}),
                }
            )
        return {"broker_profiles": broker_items}
    patch_agent = agent or StudioPatchAgent(
        cp, provider=provider, model=model, config_path=config_path
    )
    hub = _EventHub()
    ui_dir = static_dir or STATIC_DIR
    trials: Dict[str, Dict[str, Any]] = {}
    trial_logs: Dict[str, deque[Dict[str, Any]]] = {}
    trial_log_seq: Dict[str, int] = {}
    active_trial_ids: set[str] = set()
    trial_tasks_by_id: Dict[str, asyncio.Task] = {}
    running_devices: set[str] = set()
    trial_tasks: set[asyncio.Task] = set()
    log_lock = threading.Lock()
    loop_ref: Dict[str, Any] = {"loop": None, "thread_id": None}
    saved_logger_level: Dict[str, Optional[int]] = {"level": None}

    def _trial_summary(info: Dict[str, Any]) -> Dict[str, Any]:
        tid = info["trial_id"]
        with log_lock:
            log_count = trial_log_seq.get(tid, 0)
        return {
            "trial_id": tid,
            "workflow_id": info["workflow_id"],
            "version": info["version"],
            "device": info["device"],
            "profile_id": info.get("profile_id"),
            "profile_label": info.get("profile_label"),
            "on_divergence": info.get("on_divergence"),
            "status": info["status"],
            "interrupted": bool(info.get("interrupted", False)),
            "started_at": info["started_at"],
            "finished_at": info.get("finished_at"),
            "run_id": info.get("run_id"),
            "failure_reason": info.get("failure_reason"),
            "steps_completed": info.get("steps_completed"),
            "total_steps": info.get("total_steps"),
            "log_count": log_count,
        }

    def _append_trial_log(trial_id: str, level: str, source: str, message: str) -> None:
        with log_lock:
            buf = trial_logs.get(trial_id)
            if buf is None:
                return
            seq = trial_log_seq.get(trial_id, 0) + 1
            trial_log_seq[trial_id] = seq
            entry = {
                "trial_id": trial_id,
                "seq": seq,
                "ts": time.time(),
                "level": level,
                "logger": source,
                "message": message,
            }
            buf.append(entry)
        target_loop = loop_ref["loop"]
        if target_loop is not None and threading.get_ident() != loop_ref["thread_id"]:
            try:
                target_loop.call_soon_threadsafe(hub.publish, "trial_log", entry)
            except RuntimeError:
                pass
        else:
            hub.publish("trial_log", entry)

    trial_log_handler = _TrialLogHandler(active_trial_ids, _append_trial_log)

    def _prune_old_trials() -> None:
        if len(trials) <= _MAX_TRIALS_RETAINED:
            return
        for old_id in list(trials.keys()):
            if len(trials) <= _MAX_TRIALS_RETAINED:
                break
            if old_id in active_trial_ids:
                continue
            trials.pop(old_id, None)
            with log_lock:
                trial_logs.pop(old_id, None)
                trial_log_seq.pop(old_id, None)

    def _attach_trial_logging(trial_id: str) -> None:
        mobilerun_logger = logging.getLogger("mobilerun")
        with log_lock:
            was_empty = not active_trial_ids
            active_trial_ids.add(trial_id)
            if was_empty:
                if mobilerun_logger.getEffectiveLevel() > logging.INFO:
                    saved_logger_level["level"] = mobilerun_logger.level
                    mobilerun_logger.setLevel(logging.INFO)
                else:
                    saved_logger_level["level"] = None
                mobilerun_logger.addHandler(trial_log_handler)

    def _detach_trial_logging(trial_id: str) -> None:
        mobilerun_logger = logging.getLogger("mobilerun")
        with log_lock:
            active_trial_ids.discard(trial_id)
            if not active_trial_ids:
                mobilerun_logger.removeHandler(trial_log_handler)
                if saved_logger_level["level"] is not None:
                    mobilerun_logger.setLevel(saved_logger_level["level"])
                    saved_logger_level["level"] = None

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
        if isinstance(exc, Timeout):
            return JSONResponse({"error": "WORKFLOW_BUSY", "message": "工作流正在修改，请稍后重试"}, status_code=409)
        logger.exception("Unhandled Studio API error")
        return JSONResponse({"error": "INTERNAL_ERROR", "message": "Studio 请求处理失败"}, status_code=500)

    def _confirmed_operator(body: Dict[str, Any]) -> str:
        if body.get("actor") == "agent" or body.get("confirm") is not True:
            raise ControlPlaneError("HUMAN_ONLY_GATE", "此操作需要在 Studio 中人工确认", status_code=403)
        return "studio-operator"

    def _required_revision(body: Dict[str, Any]) -> str:
        revision = body.get("revision")
        if not isinstance(revision, str) or not revision:
            raise ControlPlaneError("REVISION_REQUIRED", "需要提交已审阅的工作流修订号", status_code=409)
        return revision

    async def health(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "ok": True,
                "auth_required": bool(token),
                "ui_built": (ui_dir / "index.html").is_file(),
            }
        )

    async def list_devices(request: Request) -> JSONResponse:
        return JSONResponse({"devices": await cp.list_devices()})

    async def list_workflows(request: Request) -> JSONResponse:
        try:
            return JSONResponse(
                {"workflows": cp.list_workflows(), "agent_model": patch_agent.model_name()}
            )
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
                revision=body.get("revision"),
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
                revision=_required_revision(body),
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
                actor=_confirmed_operator(body),
                revision=_required_revision(body),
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
                actor=_confirmed_operator(body),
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
                revision=body.get("revision"),
            )
            return JSONResponse(res)
        except Exception as exc:
            return _handle_error(exc)

    async def list_trial_profiles(_: Request) -> JSONResponse:
        try:
            return JSONResponse({"sources": _list_trial_profile_sources()})
        except Exception as exc:
            return _handle_error(exc)

    async def start_trial(request: Request) -> JSONResponse:
        try:
            wf_id = request.path_params["workflow_id"]
            version = int(request.path_params["version"])
            body = await _json_body(request) if await request.body() else {}
            wf = cp.get_workflow(wf_id, version)
            if not wf["validation"]["valid"]:
                raise ControlPlaneError(
                    "VALIDATION_FAILED",
                    "工作流静态校验未通过：" + "; ".join(wf["validation"]["errors"]),
                )
            trial_spec = wf.get("trial_spec") or {}
            if body.get("dry_run") is True:
                return JSONResponse(
                    {
                        "status": "DRY_RUN",
                        "version": version,
                        "revision": wf["revision"],
                        "validation": wf["validation"],
                        "live_trial_allowed": True,
                        "trial_spec": trial_spec,
                    }
                )
            device = body.get("device")
            if not isinstance(device, str) or not device.strip():
                raise ControlPlaneError("DEVICE_REQUIRED", "请选择一台在线设备")
            # Default to the workflow's own policy: recover workflows (e.g.
            # broker place/verify) get AI recovery during live trials too,
            # while stop workflows (e.g. cancel) keep failing fast.
            raw_on_divergence = body.get("on_divergence")
            policy = wf.get("policy") if isinstance(wf.get("policy"), dict) else {}
            if raw_on_divergence in (None, ""):
                raw_on_divergence = policy.get("on_divergence") or "stop"
            on_divergence = str(raw_on_divergence)
            if on_divergence not in {"stop", "recover"}:
                raise ControlPlaneError("BAD_REQUEST", "on_divergence 仅支持 stop 或 recover")
            revision = _required_revision(body)
            if revision != wf["revision"]:
                raise ControlPlaneError("REVISION_CONFLICT", "工作流已变化，请重新审阅", status_code=409)
            raw_params = body.get("params") or {}
            if not isinstance(raw_params, dict):
                raise ControlPlaneError("BAD_REQUEST", "params must be an object")

            profile_id_raw = body.get("profile_id")
            profile_id = str(profile_id_raw).strip() if profile_id_raw is not None else ""
            profile_source = str(
                body.get("profile_source") or trial_spec.get("profile_source") or ""
            ).strip()
            merged_params: Dict[str, Any] = {}
            profile_label: Optional[str] = None
            if profile_id:
                if profile_source != "broker_profiles":
                    raise ControlPlaneError(
                        "BAD_REQUEST",
                        f"不支持的配置档案源：{profile_source or '(空)'}",
                    )
                profiles = load_broker_profiles(_resolve_profiles_path())
                profile = profiles.get(profile_id)
                if not isinstance(profile, dict):
                    raise ControlPlaneError("PROFILE_NOT_FOUND", f"未找到配置档案：{profile_id}")
                merged_params.update(profile)
                merged_params["broker_id"] = profile_id
                broker_name = str(profile.get("broker_name") or profile_id)
                profile_label = (
                    f"{broker_name} ({profile_id})" if broker_name != profile_id else profile_id
                )

            for key, value in raw_params.items():
                if not isinstance(key, str) or not key or value is None:
                    continue
                text_val = str(value)
                if text_val == "" and key in merged_params:
                    continue
                merged_params[key] = value

            declared_schema = (
                wf.get("parameters") if isinstance(wf.get("parameters"), dict) else {}
            )
            for name, spec in declared_schema.items():
                if (
                    name not in merged_params
                    and isinstance(spec, dict)
                    and spec.get("default") is not None
                ):
                    merged_params[name] = spec["default"]

            if declared_schema:
                merged_params = {k: v for k, v in merged_params.items() if k in declared_schema}

            missing_params = [
                p["name"]
                for p in (trial_spec.get("parameters") or [])
                if p.get("required") and not str(merged_params.get(p["name"]) or "").strip()
            ]
            if missing_params:
                hint = (
                    f"请先选择券商配置档案或补全参数：{', '.join(missing_params)}"
                    if trial_spec.get("profile_source") == "broker_profiles" and not profile_id
                    else f"缺少必填试跑参数：{', '.join(missing_params)}"
                )
                raise ControlPlaneError("PARAMS_REQUIRED", hint)

            if not any(
                info.get("serial") == device and info.get("state") == "device"
                for info in await cp.list_devices()
            ):
                raise ControlPlaneError("DEVICE_UNAVAILABLE", "所选设备已离线或未经授权", status_code=409)
            if device in running_devices:
                raise ControlPlaneError("DEVICE_BUSY", "所选设备正在试跑", status_code=409)
            running_devices.add(device)
            trial_id = uuid.uuid4().hex[:10]
            _prune_old_trials()
            with log_lock:
                trial_logs[trial_id] = deque(maxlen=_MAX_TRIAL_LOGS)
                trial_log_seq[trial_id] = 0
            trials[trial_id] = {
                "trial_id": trial_id,
                "workflow_id": wf_id,
                "version": version,
                "device": device,
                "profile_id": profile_id or None,
                "profile_label": profile_label,
                "on_divergence": on_divergence,
                "status": "RUNNING",
                "interrupted": False,
                "started_at": time.time(),
            }
            hub.publish("trial_started", _trial_summary(trials[trial_id]))

            async def _runner() -> None:
                loop_ref["loop"] = asyncio.get_running_loop()
                loop_ref["thread_id"] = threading.get_ident()
                ctx_token = _CURRENT_TRIAL_ID.set(trial_id)
                _attach_trial_logging(trial_id)
                try:
                    logger.info(
                        "🚀 真机试跑启动 [trial=%s]：%s v%s · 设备 %s%s",
                        trial_id,
                        wf_id,
                        version,
                        device,
                        f" · 档案 {profile_label}" if profile_label else "",
                    )
                    result = await cp.registry.run(
                        wf_id,
                        version=version,
                        device_serial=device,
                        on_divergence=on_divergence,
                        allow_draft=True,
                        params=merged_params,
                        provider=provider,
                        model=model,
                        config_path=config_path,
                        expected_revision=revision,
                        studio_trial=True,
                        trigger={
                            "source": "studio_trial",
                            "trial_id": trial_id,
                            **(
                                {"profile_source": profile_source, "profile_id": profile_id}
                                if profile_id
                                else {}
                            ),
                        },
                    )
                    run_id = result.details.get("run_id")
                    trials[trial_id].update(
                        {
                            "status": result.status,
                            "interrupted": not result.success,
                            "run_id": run_id,
                            "failure_reason": result.failure_reason,
                            "steps_completed": result.steps_completed,
                            "total_steps": result.total_steps,
                            "result": result.as_dict(),
                            "finished_at": time.time(),
                        }
                    )
                    if result.success:
                        logger.info(
                            "🏁 真机试跑完成 [trial=%s] · 状态=%s (%s/%s 步)%s",
                            trial_id,
                            result.status,
                            result.steps_completed,
                            result.total_steps,
                            f" · run_id={run_id}" if run_id else "",
                        )
                    else:
                        logger.error(
                            "🛑 真机试跑中断 [trial=%s] · 状态=%s (%s/%s 步)：%s",
                            trial_id,
                            result.status,
                            result.steps_completed,
                            result.total_steps,
                            result.failure_reason or "未知原因",
                        )
                except asyncio.CancelledError:
                    trials[trial_id].update(
                        {
                            "status": "INTERRUPTED",
                            "interrupted": True,
                            "failure_reason": "试跑已中止或服务关闭",
                            "finished_at": time.time(),
                        }
                    )
                    logger.error(
                        "🛑 真机试跑中断 [trial=%s] · 状态=INTERRUPTED：试跑已中止或服务关闭",
                        trial_id,
                    )
                    raise
                except Exception as exc:
                    error_reason = f"{type(exc).__name__}: {exc}"
                    trials[trial_id].update(
                        {
                            "status": "FAILED",
                            "interrupted": True,
                            "failure_reason": error_reason,
                            "finished_at": time.time(),
                        }
                    )
                    logger.error(
                        "🛑 真机试跑异常中断 [trial=%s] · 状态=FAILED：%s",
                        trial_id,
                        error_reason,
                    )
                finally:
                    if trials[trial_id].get("status") == "RUNNING":
                        trials[trial_id].update(
                            {
                                "status": "INTERRUPTED",
                                "interrupted": True,
                                "failure_reason": "试跑意外中断",
                                "finished_at": time.time(),
                            }
                        )
                        logger.error(
                            "🛑 真机试跑意外中断 [trial=%s] · 状态=INTERRUPTED",
                            trial_id,
                        )
                    running_devices.discard(device)
                    trial_tasks_by_id.pop(trial_id, None)
                    hub.publish("trial_finished", _trial_summary(trials[trial_id]))
                    _detach_trial_logging(trial_id)
                    _CURRENT_TRIAL_ID.reset(ctx_token)

            task = asyncio.create_task(_runner())
            trial_tasks.add(task)
            trial_tasks_by_id[trial_id] = task
            task.add_done_callback(trial_tasks.discard)
            return JSONResponse(_trial_summary(trials[trial_id]), status_code=202)
        except Exception as exc:
            return _handle_error(exc)

    async def list_trials(request: Request) -> JSONResponse:
        wf_filter = request.query_params.get("workflow_id")
        items = [
            _trial_summary(info)
            for info in reversed(list(trials.values()))
            if not wf_filter or info["workflow_id"] == wf_filter
        ]
        return JSONResponse({"trials": items})

    async def get_trial(request: Request) -> JSONResponse:
        trial_id = request.path_params["trial_id"]
        info = trials.get(trial_id)
        if not info:
            return JSONResponse({"error": "NOT_FOUND", "message": "trial not found"}, status_code=404)
        payload = {**info, "log_count": trial_log_seq.get(trial_id, 0)}
        return JSONResponse(payload)

    async def get_trial_logs(request: Request) -> JSONResponse:
        try:
            trial_id = request.path_params["trial_id"]
            info = trials.get(trial_id)
            if not info:
                return JSONResponse({"error": "NOT_FOUND", "message": "trial not found"}, status_code=404)
            after_raw = request.query_params.get("after", "0")
            try:
                after = int(after_raw)
            except ValueError as exc:
                raise ControlPlaneError("BAD_REQUEST", "after must be an integer") from exc
            with log_lock:
                entries = [item for item in trial_logs.get(trial_id, ()) if item["seq"] > after]
                next_seq = trial_log_seq.get(trial_id, 0)
            return JSONResponse(
                {
                    "trial": _trial_summary(info),
                    "logs": entries,
                    "next_seq": next_seq,
                }
            )
        except Exception as exc:
            return _handle_error(exc)

    async def cancel_trial(request: Request) -> JSONResponse:
        try:
            trial_id = request.path_params["trial_id"]
            info = trials.get(trial_id)
            if not info:
                return JSONResponse({"error": "NOT_FOUND", "message": "trial not found"}, status_code=404)
            body = await _json_body(request) if await request.body() else {}
            _confirmed_operator(body)
            task = trial_tasks_by_id.get(trial_id)
            if task is None or task.done() or info.get("status") != "RUNNING":
                return JSONResponse({"trial": _trial_summary(info), "cancelling": False})
            logger.warning("⏹️ 收到人工中止请求 [trial=%s]，正在中断真机试跑...", trial_id)
            _append_trial_log(
                trial_id,
                "WARNING",
                __name__,
                "⏹️ 收到人工中止请求，正在中断真机试跑...",
            )
            task.cancel()
            return JSONResponse({"trial": _trial_summary(info), "cancelling": True})
        except Exception as exc:
            return _handle_error(exc)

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

    def _schedules_payload() -> Dict[str, Any]:
        cfg = load_schedules_config(sched_cfg_path)
        tz = get_timezone(cfg.get("timezone") or "Asia/Shanghai")
        today = datetime.now(tz).date()
        states: Dict[str, Any] = {}
        latest_batches: Dict[str, Any] = {}
        for sched in cfg.get("schedules") or []:
            sid = sched["id"]
            st = schedule_store.get_schedule_state(sid)
            states[sid] = {
                **st,
                "next_day": next_pending_day(sched, today, st.get("completed_slots")),
            }
            recent = schedule_store.list_batches(sid, limit=1)
            latest_batches[sid] = recent[0] if recent else None
        profile_file = cfg.get("profile_path") or str(DEFAULT_PROFILES_PATH)
        return {
            "config_path": str(sched_cfg_path),
            "config": cfg,
            "daemon": schedule_store.daemon_status(),
            "broker_profiles": list_safe_broker_profiles(profile_file),
            "states": states,
            "latest_batches": latest_batches,
        }

    async def get_schedules(_: Request) -> JSONResponse:
        try:
            return JSONResponse(_schedules_payload())
        except Exception as exc:
            return _handle_error(exc)

    async def put_schedules(request: Request) -> JSONResponse:
        try:
            body = await _json_body(request)
            raw_cfg = body.get("config") if isinstance(body.get("config"), dict) else body
            save_schedules_config(sched_cfg_path, raw_cfg)
            hub.publish("schedules_updated", {})
            return JSONResponse(_schedules_payload())
        except Exception as exc:
            return _handle_error(exc)

    async def resume_schedule_api(request: Request) -> JSONResponse:
        try:
            sid = request.path_params["schedule_id"]
            body = await _json_body(request)
            if not body.get("confirm"):
                return JSONResponse(
                    {
                        "error": "HUMAN_GATE_REQUIRED",
                        "message": "解除熔断前需人工核对账户委托，并显式传入 confirm=true",
                    },
                    status_code=403,
                )
            note = str(body.get("note") or "Studio 人工确认后解除熔断")
            state = schedule_store.resume_schedule(sid, note=note)
            hub.publish("schedules_updated", {"schedule_id": sid})
            return JSONResponse({"schedule_id": sid, "state": state})
        except Exception as exc:
            return _handle_error(exc)

    async def list_schedule_batches(request: Request) -> JSONResponse:
        try:
            sid = request.path_params["schedule_id"]
            raw_limit = request.query_params.get("limit", "14")
            try:
                limit = max(1, min(60, int(raw_limit)))
            except ValueError:
                limit = 14
            return JSONResponse(
                {"schedule_id": sid, "batches": schedule_store.list_batches(sid, limit=limit)}
            )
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
        if rel.startswith("api/"):
            return JSONResponse({"error": "NOT_FOUND"}, status_code=404)
        if rel:
            candidate = (ui_dir / rel).resolve()
            if str(candidate).startswith(str(ui_dir.resolve()) + "/") and candidate.is_file():
                media_type, _ = mimetypes.guess_type(str(candidate))
                return FileResponse(candidate, media_type=media_type)
        index_html = ui_dir / "index.html"
        if index_html.is_file():
            # Asset names change with every build, so a cached page would keep showing the old UI.
            return FileResponse(index_html, media_type="text/html", headers={"Cache-Control": "no-cache"})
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
        Route("/api/trials", list_trials, methods=["GET"]),
        Route("/api/trial-profiles", list_trial_profiles, methods=["GET"]),
        Route("/api/trials/{trial_id}", get_trial, methods=["GET"]),
        Route("/api/trials/{trial_id}/logs", get_trial_logs, methods=["GET"]),
        Route("/api/trials/{trial_id}/cancel", cancel_trial, methods=["POST"]),
        Route("/api/schedules", get_schedules, methods=["GET"]),
        Route("/api/schedules", put_schedules, methods=["PUT"]),
        Route("/api/schedules/{schedule_id}/resume", resume_schedule_api, methods=["POST"]),
        Route("/api/schedules/{schedule_id}/batches", list_schedule_batches, methods=["GET"]),
        Route("/api/workflows/{workflow_id}/runs", list_runs, methods=["GET"]),
        Route("/api/workflows/{workflow_id}/runs/{run_id}", get_run_detail, methods=["GET"]),
        Route("/api/workflows/{workflow_id}/runs/{run_id}/artifacts/{rel_path:path}", get_run_artifact, methods=["GET"]),
        Route("/", serve_spa, methods=["GET"]),
        Route("/{full_path:path}", serve_spa, methods=["GET"]),
    ]

    @asynccontextmanager
    async def lifespan(app: Starlette):
        def snapshot() -> dict[Path, int]:
            return {
                path: path.stat().st_mtime_ns
                for pattern in ("*/active.json", "*/versions/*/workflow.json")
                for path in cp.root.glob(pattern)
                if path.is_file()
            }

        async def watch_registry(previous: dict[Path, int]) -> None:
            while True:
                await asyncio.sleep(1)
                try:
                    current = await asyncio.to_thread(snapshot)
                except FileNotFoundError:
                    continue
                if current != previous:
                    previous = current
                    hub.publish("registry_updated", {})

        watcher = asyncio.create_task(watch_registry(await asyncio.to_thread(snapshot)))
        try:
            yield
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            if trial_tasks:
                for task in list(trial_tasks):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*trial_tasks, return_exceptions=True)

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.startup_token = token
    app.state.control_plane = cp
    app.state.event_hub = hub
    if token:
        app.add_middleware(_TokenAuthMiddleware, token=token)
    return app


def _configure_studio_terminal_logging() -> None:
    """Ensure Studio server terminal displays timestamped Mobilerun INFO/ERROR logs."""
    mobilerun_logger = logging.getLogger("mobilerun")
    if mobilerun_logger.level == logging.NOTSET or mobilerun_logger.level > logging.INFO:
        mobilerun_logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")
    if mobilerun_logger.handlers:
        for handler in mobilerun_logger.handlers:
            if handler.formatter is None:
                handler.setFormatter(formatter)
    else:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(formatter)
        mobilerun_logger.addHandler(handler)
        mobilerun_logger.propagate = False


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
    _configure_studio_terminal_logging()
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
    uvicorn.run(app, host=host, port=port, log_level="info", access_log=False)

"""Unified AI-Native workflow control plane shared by Studio UI, CLI, and Agents.

All draft edits, semantic diffs, deterministic rule simulations, trial evidence
queries, publications, and rollbacks flow through :class:`WorkflowControlPlane`
so the Web canvas, CLI commands, and external Agents operate on one source of
truth with identical guardrails.
"""

from __future__ import annotations

import copy
import json
import re
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

from mobilerun.capabilities import (
    capability_parameter_hints,
    resolve_capabilities,
    workflow_capability_names,
)
from mobilerun.macro.action_spec import action_name, is_high_risk_action
from mobilerun.macro.assertions import AssertionVerdict, evaluate_scoped_assertion
from mobilerun.macro.branches import BRANCH_ACTION, compile_branches, evaluate_branch
from mobilerun.macro.recovery_agent import ScopedRecoveryAgent
from mobilerun.macro.recovery_context import redact, step_intent
from mobilerun.macro.state import MACRO_SCHEMA_VERSION
from mobilerun.workflow.registry import RevisionConflict, WorkflowRegistry
from mobilerun.workflow.run_paths import find_run_dir, list_run_dirs

_ASSERT_ACTIONS = frozenset(
    {
        "assert_scoped_field",
        "verify_order_status",
        "verify_order_funds",
        "verify_money_sum",
        "verify_nodes_text_equal",
    }
)
_SUBFLOW_ACTIONS = frozenset({"ensure_broker_session", "start_app", "stop_app"})
_TEMPLATE_VAR_RE = re.compile(r"\{\{([a-zA-Z_][a-zA-Z0-9_]*)\}\}")
_SECRET_KEY_TOKENS = ("secret", "password", "token", "key")
_IGNORED_TEMPLATE_FIELDS = frozenset({"notes", "recovery_notes"})


def is_secret_param_name(name: str) -> bool:
    lower = name.lower()
    return any(tok in lower for tok in _SECRET_KEY_TOKENS)


def extract_template_variable_usages(
    actions: List[Dict[str, Any]],
) -> Dict[str, List[tuple[int, str]]]:
    """Return ordered ``{{var}}`` names mapped to ``(1-based step_no, step_title)`` usages."""
    usages: Dict[str, List[tuple[int, str]]] = {}

    def _walk(
        value: Any,
        seen: set[str],
        found: List[str],
        *,
        is_action_root: bool = False,
    ) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if is_action_root and key in _IGNORED_TEMPLATE_FIELDS:
                    continue
                _walk(item, seen, found)
        elif isinstance(value, list):
            for item in value:
                _walk(item, seen, found)
        elif isinstance(value, str) and "{{" in value:
            for match in _TEMPLATE_VAR_RE.finditer(value):
                var = match.group(1)
                if var not in seen:
                    seen.add(var)
                    found.append(var)

    for idx, action in enumerate(actions):
        if not isinstance(action, dict):
            continue
        found_in_step: List[str] = []
        _walk(action, set(), found_in_step, is_action_root=True)
        if not found_in_step:
            continue
        raw_title = str(action.get("label") or action.get("intent") or action_name(action) or "").strip()
        clean_title = _TEMPLATE_VAR_RE.sub("", raw_title).strip(" :：-")
        if not clean_title:
            clean_title = action_name(action)
        step_ref = (idx + 1, clean_title)
        for var in found_in_step:
            usages.setdefault(var, []).append(step_ref)

    return usages


def extract_template_variables(actions: List[Dict[str, Any]]) -> List[str]:
    """Return ordered, deduplicated ``{{var}}`` placeholder names used in executable action fields."""
    return list(extract_template_variable_usages(actions).keys())


def _first_non_empty_text(mapping: Dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _fallback_usage_description(usages: List[tuple[int, str]]) -> str:
    if not usages:
        return ""
    step_nums = "、".join(f"#{num}" for num, _ in usages[:3])
    if len(usages) > 3:
        step_nums += " 等"
    first_title = usages[0][1]
    return f"用于步骤 {step_nums}（{first_title}）" if first_title else f"用于步骤 {step_nums}"


def describe_trial_spec(
    meta: Dict[str, Any],
    macro: Dict[str, Any],
    cap_names: List[str],
) -> Dict[str, Any]:
    """Describe generic runtime inputs (profile source / parameters) for a workflow trial."""
    schema = meta.get("parameters") if isinstance(meta.get("parameters"), dict) else {}
    template_usages = extract_template_variable_usages(macro.get("actions") or [])
    template_vars = list(template_usages.keys())
    template_set = set(template_vars)
    cap_hints = capability_parameter_hints(cap_names)

    def _resolve_meta(name: str, raw_spec: Any) -> tuple[str, str]:
        spec_dict = raw_spec if isinstance(raw_spec, dict) else {}
        hint = cap_hints.get(name) or {}
        label = _first_non_empty_text(spec_dict, ("label", "title")) or _first_non_empty_text(
            hint, ("label", "title")
        )
        description = (
            _first_non_empty_text(spec_dict, ("description", "note", "hint"))
            or _first_non_empty_text(hint, ("description", "note", "hint"))
            or _fallback_usage_description(template_usages.get(name) or [])
        )
        return label, description

    param_specs: List[Dict[str, Any]] = []
    seen_params: set[str] = set()
    for name, raw_spec in schema.items():
        if not isinstance(name, str) or not name:
            continue
        seen_params.add(name)
        default_val: Optional[str] = None
        required = False
        if isinstance(raw_spec, dict):
            required = bool(raw_spec.get("required", False))
            if raw_spec.get("default") is not None:
                default_val = str(raw_spec["default"])
        if name in template_set and default_val is None:
            required = True
        label, description = _resolve_meta(name, raw_spec)
        param_specs.append(
            {
                "name": name,
                "label": label,
                "description": description,
                "required": required,
                "default": default_val,
                "sensitive": is_secret_param_name(name),
                "from_template": name in template_set,
                "from_schema": True,
            }
        )

    for name in template_vars:
        if name in seen_params:
            continue
        seen_params.add(name)
        label, description = _resolve_meta(name, None)
        param_specs.append(
            {
                "name": name,
                "label": label,
                "description": description,
                "required": True,
                "default": None,
                "sensitive": is_secret_param_name(name),
                "from_template": True,
                "from_schema": False,
            }
        )

    # Paper trading has the capability for its guards but logs in to no broker.
    needs_broker = "broker_inspection" in cap_names and "broker_name" in seen_params
    profile_source = "broker_profiles" if needs_broker else None
    return {
        "profile_source": profile_source,
        "parameters": param_specs,
    }


class ControlPlaneError(ValueError):
    """Structured error carrying a stable machine code and HTTP status."""

    def __init__(self, code: str, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code

    def as_dict(self) -> Dict[str, Any]:
        return {"error": self.code, "message": self.message}


def classify_node_kind(action: Dict[str, Any], action_specs: Dict[str, Any]) -> str:
    if is_high_risk_action(action, action_specs):
        return "risk"
    kind = action_name(action)
    if kind == BRANCH_ACTION:
        return "branch"
    if kind in _ASSERT_ACTIONS:
        return "assert"
    if kind in _SUBFLOW_ACTIONS:
        return "subflow"
    return "act"


def _expected_values_of(action: Dict[str, Any]) -> List[str]:
    raw = action.get("expected_values")
    if raw is None:
        raw = action.get("status_texts")
    if raw is None:
        return []
    if isinstance(raw, str):
        return [p.strip() for p in raw.replace("，", ",").replace("|", ",").split(",") if p.strip()]
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    return [str(raw).strip()] if str(raw).strip() else []


def _selector_short(selector: Any) -> str:
    if not isinstance(selector, dict) or not selector:
        return ""
    if selector.get("text"):
        return str(selector["text"])
    if selector.get("resource_id"):
        return str(selector["resource_id"]).split("/")[-1]
    if selector.get("content_description"):
        return str(selector["content_description"])
    return next(iter(str(v) for v in selector.values() if v), "")


def describe_step_card(index: int, action: Dict[str, Any], action_specs: Dict[str, Any]) -> Dict[str, Any]:
    """Project one raw macro action into a clean visual node card."""
    kind = action_name(action)
    node_kind = classify_node_kind(action, action_specs)
    step_id = str(action.get("step_id") or f"s{index + 1}_{kind or 'step'}")
    title = str(
        action.get("label")
        or action.get("intent")
        or step_intent(redact(action))
        or kind
        or f"步骤 {index + 1}"
    )
    summary = ""
    if kind == BRANCH_ACTION:
        condition = action.get("condition")
        selector = condition.get("selector") if isinstance(condition, dict) else None
        summary = f"判断控件是否存在 · {_selector_short(selector)}"
    elif kind == "assert_scoped_field":
        vals = _expected_values_of(action)
        card = action.get("cardinality") or "unique"
        key = action.get("target_key") or _selector_short(action.get("item_selector")) or "目标控件"
        summary = f"核验 {key} ∈ [{', '.join(vals[:3])}{'…' if len(vals) > 3 else ''}] ({card})"
    elif kind == "verify_order_status":
        vals = _expected_values_of(action)
        phase = action.get("phase") or "status"
        summary = f"核验委托({phase}) ∈ [{', '.join(vals[:3])}]"
    elif kind == "verify_money_sum":
        summary = f"十进制核对资金加总（容差 {action.get('tolerance', 0.01)}）"
    elif kind == "verify_order_funds":
        summary = f"等待「{action.get('expect_text', '')}」，资金不足时由 AI 调低委托数量后重新下单"
    elif kind == "verify_nodes_text_equal":
        summary = f"精确核对控件文本一致 ({_selector_short(action.get('source_selector'))})"
    elif kind == "tap_selector":
        summary = f"唯一点击控件 {_selector_short(action.get('selector')) or '(未指定)'}"
    elif kind == "tap":
        summary = f"坐标点击 ({action.get('x')}, {action.get('y')})"
    elif kind == "input_text":
        summary = f"输入并核对文本 {action.get('text', '')!r}"
    elif kind == "type_secret":
        summary = f"安全输入凭证句柄 {action.get('secret_id', '')}"
    elif kind == "ensure_broker_session":
        summary = f"确保券商会话 {action.get('broker_name', '')}"
    elif kind == "start_app":
        summary = f"冷启动应用 {action.get('package', '')}"
    elif kind == "stop_app":
        summary = f"关闭应用 {action.get('package', '')}"
    elif kind == "wait":
        summary = f"等待 {action.get('duration', 1.0)} 秒"
    elif kind == "cancel_active_order":
        summary = f"高风险：仅撤「{action.get('history_header_text', '其他')}」之上唯一活动委托"
    else:
        summary = str(action.get("notes") or kind)

    package = (
        action.get("page_package")
        or action.get("package")
        or ((action.get("pre_state") or {}).get("phone_state") or {}).get("package")
        or ""
    )
    timeout_s = action.get("timeout_s")
    if timeout_s is None:
        timeout_s = action.get("status_wait_seconds")
    if timeout_s is None and kind == "wait":
        timeout_s = action.get("duration", 1.0)
    max_refreshes = action.get("max_refreshes")
    if max_refreshes is None and kind == "verify_order_status":
        max_refreshes = action.get("refresh_retries", 1)

    return {
        "index": index,
        "step_id": step_id,
        "action_type": kind,
        "node_kind": node_kind,
        "title": title,
        "summary": summary,
        "side_effect": "irreversible" if node_kind == "risk" else "none",
        "page": str(action.get("page_name") or package or ""),
        "expected_values": _expected_values_of(action) if node_kind == "assert" else [],
        "timeout_s": timeout_s,
        "max_refreshes": max_refreshes,
        "action": redact(action),
    }


def describe_recoveries(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Project the journal into one timeline per AI recovery, in the order things happened."""
    sessions: List[Dict[str, Any]] = []
    trigger = None
    for ev in events:
        et = ev.get("event")
        if et == "divergence":
            trigger = ev.get("reason")
            continue
        if et == "recovery_start":
            context = ev.get("context") or {}
            sessions.append(
                {
                    "index": int(ev["step_index"]),
                    "trigger": trigger,
                    "status": "RUNNING",
                    "reason": None,
                    "started_at": ev.get("timestamp"),
                    "finished_at": None,
                    "llm_calls": 0,
                    "observed": {
                        "nodes": len((context.get("current_state") or {}).get("nodes") or []),
                        "steps": len(context.get("workflow_steps") or []),
                        "lessons": len(context.get("recovery_lessons") or []),
                    },
                    "lesson_saved": False,
                    "events": [],
                }
            )
            continue
        if not sessions:
            continue
        session = sessions[-1]
        timeline = session["events"]
        if et == "recovery_prompt":
            session["llm_calls"] += 1
            timeline.append({"type": "decision", "reason": None, "seconds": None})
        elif et == "recovery_llm" and timeline:
            try:
                reason = ScopedRecoveryAgent._parse_payload(ev.get("content") or "").get("reason")
            except ValueError:
                reason = None
            timeline[-1].update(reason=str(reason or "模型没有给出说明"), seconds=ev.get("elapsed_seconds"))
        elif et == "recovery_action_started":
            timeline.append(
                {
                    "type": "action",
                    "action": ev.get("action") or {},
                    "success": None,
                    "before": ev.get("before_screenshot_path"),
                    "after": None,
                }
            )
        elif et == "recovery_action" and timeline:
            timeline[-1].update(success=bool(ev.get("success")), after=ev.get("screenshot_path"))
        elif et == "recovery_action_rejected":
            timeline.append({"type": "rejected", "action": ev.get("action") or {}, "reason": ev.get("reason")})
        elif et == "recovery_verified":
            timeline.append(
                {
                    "type": "verified",
                    "success": bool(ev.get("verified")),
                    "reason": ev.get("reason"),
                    "completed_step": bool(ev.get("completed_step")),
                }
            )
        elif et == "recovery":
            session.update(
                status=ev.get("status"), reason=ev.get("reason"), finished_at=ev.get("timestamp")
            )
        elif et == "recovery_lesson_saved":
            session["lesson_saved"] = True
    return sessions


def describe_branches(actions: List[Dict[str, Any]]) -> list[dict[str, int]]:
    """Render the same branch boundaries validated and used at runtime."""
    try:
        return [asdict(branch) for branch in compile_branches(actions).branches.values()]
    except ValueError:
        return []


def _logistics_demo_template() -> Dict[str, Any]:
    pkg = "com.example.logistics"
    return {
        "name": "查询指定物流单并核查派送状态",
        "parameters": {
            "waybill_no": {
                "label": "运单号",
                "description": "要查询的物流运单编号",
                "default": "SF1234567890",
                "required": True,
            },
        },
        "capabilities": [],
        "entry_check": {"type": "package", "package": pkg},
        "actions": [
            {
                "step_id": "s1_open_app",
                "action_type": "start_app",
                "package": pkg,
                "label": "打开快递助手首页",
                "intent": "冷启动快递助手并等待首页就绪",
                "notes": "可替换为你的真实测试 App 包名",
                "recovery_notes": [],
                "pre_state": {"phone_state": {"package": pkg}, "nodes": []},
            },
            {
                "step_id": "s2_input_waybill",
                "action_type": "input_text",
                "label": "输入运单号并核对",
                "intent": "向搜索框输入运单号并校验文字落入同一控件",
                "text": "{{waybill_no}}",
                "clear": True,
                "notes": "",
                "recovery_notes": [],
                "pre_state": {
                    "phone_state": {"package": pkg},
                    "nodes": [{"resource_id": f"{pkg}:id/search_input", "text": ""}],
                },
            },
            {
                "step_id": "s3_tap_search",
                "action_type": "tap_selector",
                "label": "点击查询按钮",
                "intent": "唯一点击查询按钮进入运单结果页",
                "selector": {"resource_id": f"{pkg}:id/btn_search", "text": "查询"},
                "notes": "",
                "recovery_notes": [],
                "pre_state": {
                    "phone_state": {"package": pkg},
                    "nodes": [{"resource_id": f"{pkg}:id/btn_search", "text": "查询"}],
                },
            },
            {
                "step_id": "s4_check_status",
                "action_type": "assert_scoped_field",
                "label": "核查运单派送状态",
                "intent": "在当前结果区唯一锁定目标运单并核查状态（隔离历史旧单）",
                "page_name": "logistics/waybill_result",
                "page_package": pkg,
                "page_anchors": [
                    {"resource_id": f"{pkg}:id/section_result_header", "text": "查询结果"}
                ],
                "blocked_by": [{"resource_id": f"{pkg}:id/promo_dialog_close"}],
                "scope": {
                    "below": {"resource_id": f"{pkg}:id/section_result_header"},
                    "above": {"resource_id": f"{pkg}:id/section_history_divider"},
                    "exclude": [{"resource_id": f"{pkg}:id/search_input"}],
                },
                "target_key": "{{waybill_no}}",
                "cardinality": "unique",
                "field_selector": {"resource_id": f"{pkg}:id/tv_status"},
                "expect_op": "wildcard_in_set",
                "expected_values": ["派送中", "已签收"],
                "timeout_s": 10,
                "poll_s": 1.0,
                "refresh_selector": {"resource_id": f"{pkg}:id/btn_refresh"},
                "refresh_read_only": True,
                "max_refreshes": 1,
                "notes": "改允许值无需改代码；错页、旧单、多目标均阻断不误通过",
                "recovery_notes": [],
                "pre_state": {
                    "phone_state": {"package": pkg},
                    "nodes": [{"resource_id": f"{pkg}:id/section_result_header", "text": "查询结果"}],
                },
            },
        ],
    }


class WorkflowControlPlane:
    """Canonical backend service for Mobilerun workflow authoring, review, and governance."""

    def __init__(self, root: str | Path = "workflows"):
        self.registry = WorkflowRegistry(root)
        self.root = self.registry.root

    def _active_version(self, workflow_id: str) -> Optional[int]:
        active_path = self.registry._workflow_dir(workflow_id) / "active.json"
        if not active_path.exists():
            return None
        try:
            return int(self.registry._read_json(active_path)["version"])
        except (OSError, ValueError, KeyError, json.JSONDecodeError):
            return None

    def list_versions(self, workflow_id: str) -> List[Dict[str, Any]]:
        versions_dir = self.registry._workflow_dir(workflow_id) / "versions"
        if not versions_dir.exists():
            return []
        active_v = self._active_version(workflow_id)
        items: List[Dict[str, Any]] = []
        for path in sorted(versions_dir.iterdir(), key=lambda item: int(item.name) if item.name.isdigit() else -1):
            if not path.is_dir() or not path.name.isdigit():
                continue
            wf_file = path / "workflow.json"
            if not wf_file.is_file():
                continue
            try:
                meta = self.registry._read_json(wf_file)
            except (OSError, json.JSONDecodeError):
                continue
            ver = int(meta.get("version", int(path.name)))
            items.append(
                {
                    "version": ver,
                    "status": meta.get("status", "draft"),
                    "is_active": ver == active_v,
                    "created_at": meta.get("created_at"),
                    "parent_version": meta.get("parent_version"),
                    "review_note": meta.get("review_note", ""),
                }
            )
        return items

    def list_workflows(self) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        for directory in sorted(self.root.iterdir()):
            if not directory.is_dir():
                continue
            workflow_id = directory.name
            try:
                versions = self.list_versions(workflow_id)
            except ValueError:
                continue
            if not versions:
                continue
            active_v = self._active_version(workflow_id)
            latest_v = versions[-1]["version"]
            display_v = latest_v
            meta = self.registry.inspect(workflow_id, display_v)
            macro = self.registry._read_json(Path(meta["macro_path"]))
            runs = self.list_runs(workflow_id, limit=1)
            results.append(
                {
                    "id": workflow_id,
                    "name": meta.get("name") or workflow_id,
                    "active_version": active_v,
                    "latest_version": latest_v,
                    "latest_status": versions[-1]["status"],
                    "has_draft": any(v["status"] == "draft" for v in versions),
                    "version_count": len(versions),
                    "step_count": len(macro.get("actions") or []),
                    "capabilities": workflow_capability_names(workflow_id, meta),
                    "last_run": runs[0] if runs else None,
                }
            )
        return results

    def get_workflow(self, workflow_id: str, version: Optional[int] = None) -> Dict[str, Any]:
        versions = self.list_versions(workflow_id)
        if not versions:
            raise ControlPlaneError("NOT_FOUND", f"workflow {workflow_id!r} not found", status_code=404)
        # A draft in progress opens first, otherwise the live version: a higher number can be an archived or rolled-back one.
        opens = next((v for v in versions if v["is_active"] and versions[-1]["status"] != "draft"), versions[-1])
        target_v = version if version is not None else opens["version"]
        try:
            meta = self.registry.inspect(workflow_id, target_v)
        except FileNotFoundError as exc:
            raise ControlPlaneError("NOT_FOUND", str(exc), status_code=404) from exc
        macro = self.registry._read_json(Path(meta["macro_path"]))
        cap_names = workflow_capability_names(workflow_id, meta)
        action_specs = resolve_capabilities(cap_names).actions
        actions = macro.get("actions") or []
        nodes = [describe_step_card(i, act, action_specs) for i, act in enumerate(actions)]
        report = self.registry.validate(workflow_id, target_v)
        active_v = self._active_version(workflow_id)
        return {
            "id": workflow_id,
            "name": meta.get("name") or workflow_id,
            "version": int(meta["version"]),
            "status": meta.get("status", "draft"),
            "revision": self.registry.definition_revision(meta, macro),
            "is_active": int(meta["version"]) == active_v,
            "active_version": active_v,
            "latest_version": versions[-1]["version"],
            "parent_version": meta.get("parent_version"),
            "versions": versions,
            "capabilities": cap_names,
            "parameters": meta.get("parameters") or {},
            "policy": meta.get("policy") or {},
            "entry_check": meta.get("entry_check") or {},
            "completion_check": meta.get("completion_check") or {},
            "validation": report.as_dict(),
            "trial_spec": describe_trial_spec(meta, macro, cap_names),
            "nodes": nodes,
            "branches": describe_branches(actions),
            "draft_history": meta.get("draft_history") or [],
        }

    def create_workflow(
        self,
        workflow_id: str,
        name: Optional[str] = None,
        *,
        app_package: str = "",
        steps: Optional[List[Dict[str, Any]]] = None,
        parameters: Optional[Dict[str, Any]] = None,
        capabilities: Optional[List[str]] = None,
        template: str = "blank",
    ) -> Dict[str, Any]:
        try:
            self.registry._check_id(workflow_id)
        except ValueError as exc:
            raise ControlPlaneError("INVALID_ID", str(exc)) from exc
        wf_dir = self.registry._workflow_dir(workflow_id)
        if (wf_dir / "versions").exists() and any((wf_dir / "versions").iterdir()):
            raise ControlPlaneError(
                "ALREADY_EXISTS", f"workflow {workflow_id!r} already exists", status_code=409
            )

        if template == "logistics_demo" and steps is None:
            tpl = _logistics_demo_template()
            actions = tpl["actions"]
            resolved_name = name or tpl["name"]
            resolved_params = parameters if parameters is not None else tpl["parameters"]
            resolved_caps = capabilities if capabilities is not None else tpl["capabilities"]
            entry_check = tpl["entry_check"]
        else:
            resolved_name = name or workflow_id
            resolved_params = parameters or {}
            resolved_caps = capabilities or []
            entry_check = {"type": "package", "package": app_package} if app_package else {}
            actions = steps or [
                {
                    "step_id": "s1_start",
                    "action_type": "start_app" if app_package else "wait",
                    **({"package": app_package} if app_package else {"duration": 1.0}),
                    "label": f"启动 {app_package}" if app_package else "初始化等待",
                    "intent": f"打开应用 {app_package}" if app_package else "等待页面就绪",
                    "notes": "",
                    "recovery_notes": [],
                    "pre_state": (
                        {"phone_state": {"package": app_package}, "nodes": []}
                        if app_package
                        else {"phone_state": {}, "nodes": []}
                    ),
                }
            ]

        resolve_capabilities(resolved_caps)
        version_dir = wf_dir / "versions" / "0001"
        version_dir.mkdir(parents=True, exist_ok=False)
        macro = {
            "macro_schema_version": MACRO_SCHEMA_VERSION,
            "version": MACRO_SCHEMA_VERSION,
            "description": resolved_name,
            "actions": actions,
        }
        metadata = {
            "workflow_schema": 1,
            "id": workflow_id,
            "name": resolved_name,
            "source_macro": "studio",
            "platform": "android",
            "status": "draft",
            "version": 1,
            "parameters": resolved_params,
            "capabilities": resolved_caps,
            "entry_check": entry_check,
            "completion_check": {},
            "policy": {
                "on_divergence": "stop",
                "max_recoveries": 1,
                "max_agent_actions_per_recovery": 20,
                "max_recovery_seconds": 300,
                "state_timeout": 60,
                "state_threshold": 0.85,
                "allow_side_effect_retry": False,
                "auto_publish_repair": False,
            },
            "created_at": time.time(),
            "draft_history": [
                {"ts": time.time(), "actor": "tester", "rationale": f"create workflow ({template})"}
            ],
        }
        self.registry._write_json(version_dir / "macro.json", macro)
        self.registry._write_json(version_dir / "workflow.json", metadata)
        self.registry._write_json(version_dir / "studio_baseline.json", {"metadata": metadata, "macro": macro})
        return self.get_workflow(workflow_id, 1)

    def create_draft(
        self,
        workflow_id: str,
        *,
        source_version: Optional[int] = None,
        actor: str = "tester",
        rationale: str = "",
    ) -> Dict[str, Any]:
        versions = self.list_versions(workflow_id)
        if not versions:
            raise ControlPlaneError("NOT_FOUND", f"workflow {workflow_id!r} not found", status_code=404)
        base_v = source_version
        if base_v is None:
            base_v = self._active_version(workflow_id) or versions[-1]["version"]
        source = self.registry.inspect(workflow_id, base_v)
        macro = self.registry._read_json(Path(source["macro_path"]))
        wf_dir = self.registry._workflow_dir(workflow_id)
        next_v = self.registry._next_version(wf_dir)
        version_dir = wf_dir / "versions" / f"{next_v:04d}"
        version_dir.mkdir(parents=True, exist_ok=False)

        metadata = {k: v for k, v in source.items() if k != "macro_path"}
        metadata.update(
            {
                "status": "draft",
                "version": next_v,
                "parent_version": int(base_v),
                "capabilities": workflow_capability_names(workflow_id, source),
                "created_at": time.time(),
                "draft_history": [
                    {
                        "ts": time.time(),
                        "actor": actor,
                        "rationale": rationale or f"branched draft v{next_v} from v{base_v}",
                    }
                ],
            }
        )
        metadata.pop("review_note", None)
        metadata.pop("published_at", None)
        metadata.pop("published_by", None)
        self.registry._write_json(version_dir / "macro.json", macro)
        self.registry._write_json(version_dir / "workflow.json", metadata)
        self.registry._write_json(
            version_dir / "studio_baseline.json",
            {"metadata": {k: v for k, v in source.items() if k != "macro_path"}, "macro": macro},
        )
        return self.get_workflow(workflow_id, next_v)

    def _apply_operations_in_memory(
        self,
        workflow_id: str,
        metadata: Dict[str, Any],
        macro: Dict[str, Any],
        operations: List[Dict[str, Any]],
    ) -> tuple[Dict[str, Any], Dict[str, Any], List[int]]:
        if not isinstance(operations, list) or not operations:
            raise ControlPlaneError("EMPTY_PATCH", "operations must be a non-empty list")

        cap_names = workflow_capability_names(workflow_id, metadata)
        action_specs = resolve_capabilities(cap_names).actions
        new_meta = copy.deepcopy(metadata)
        new_macro = copy.deepcopy(macro)
        actions: List[Dict[str, Any]] = list(new_macro.get("actions") or [])
        affected: set[int] = set()

        for idx, action in enumerate(actions):
            action.setdefault("step_id", f"idx_{idx}")

        for raw_op in operations:
            if not isinstance(raw_op, dict):
                raise ControlPlaneError("INVALID_OP", "each patch operation must be an object")
            op = str(raw_op.get("op") or "").strip()

            if op == "update_step":
                idx = int(raw_op["index"])
                if idx < 0 or idx >= len(actions):
                    raise ControlPlaneError("INDEX_OUT_OF_RANGE", f"step index out of range: {idx}")
                step = copy.deepcopy(actions[idx])
                updates = raw_op.get("fields") or {}
                if not isinstance(updates, dict) or not updates:
                    raise ControlPlaneError("INVALID_OP", "update_step requires non-empty fields")
                if "step_id" in updates:
                    raise ControlPlaneError("FORBIDDEN_FIELD", "step_id cannot be modified")
                was_high_risk = is_high_risk_action(step, action_specs)
                if was_high_risk:
                    if updates.get("allow_retry") is True or int(updates.get("retries", 0) or 0) > 0:
                        raise ControlPlaneError(
                            "SIDE_EFFECT_GUARD",
                            "高风险/不可逆副作用步骤严禁开启自动重试 (allow_retry=true 被拦截)",
                        )
                    if "risk" in updates and str(updates["risk"]).lower() != "high":
                        raise ControlPlaneError(
                            "SIDE_EFFECT_GUARD", "严禁降低高风险步骤的 risk 风险等级"
                        )
                    if "side_effect" in updates and str(updates["side_effect"]).lower() != "irreversible":
                        raise ControlPlaneError(
                            "SIDE_EFFECT_GUARD", "严禁削弱不可逆步骤的 side_effect 标记"
                        )
                updated_kind = updates.get("action_type", action_name(step))
                if updated_kind != BRANCH_ACTION and updated_kind not in action_specs:
                    raise ControlPlaneError(
                        "UNSUPPORTED_ACTION",
                        f"unsupported action_type {updates['action_type']!r} for enabled capabilities",
                    )
                for key, val in updates.items():
                    if val is None and key in step and key != "pre_state":
                        step.pop(key, None)
                    else:
                        step[key] = val
                actions[idx] = step
                affected.add(idx)

            elif op == "insert_step":
                idx = int(raw_op.get("index", len(actions)))
                if idx < 0 or idx > len(actions):
                    raise ControlPlaneError("INDEX_OUT_OF_RANGE", f"insert index out of range: {idx}")
                step = copy.deepcopy(raw_op.get("action") or {})
                if not isinstance(step, dict) or not step:
                    raise ControlPlaneError("INVALID_OP", "insert_step requires action object")
                kind = action_name(step)
                if kind != BRANCH_ACTION and kind not in action_specs:
                    raise ControlPlaneError(
                        "UNSUPPORTED_ACTION",
                        f"unsupported action_type {kind!r} for enabled capabilities",
                    )
                if is_high_risk_action(step, action_specs) and (
                    step.get("allow_retry") is True or int(step.get("retries", 0) or 0) > 0
                ):
                    raise ControlPlaneError(
                        "SIDE_EFFECT_GUARD", "高风险步骤严禁开启自动重试"
                    )
                step.setdefault("step_id", uuid.uuid4().hex)
                if any(item.get("step_id") == step["step_id"] for item in actions):
                    raise ControlPlaneError("DUPLICATE_STEP_ID", "step_id must be unique within the workflow")
                step.setdefault("pre_state", {} if kind == BRANCH_ACTION else {"phone_state": {}, "nodes": []})
                step.setdefault("intent", step.get("label") or step_intent(redact(step)))
                step.setdefault("notes", "")
                step.setdefault("recovery_notes", [])
                actions.insert(idx, step)
                affected.add(idx)

            elif op == "delete_step":
                idx = int(raw_op["index"])
                if idx < 0 or idx >= len(actions):
                    raise ControlPlaneError("INDEX_OUT_OF_RANGE", f"step index out of range: {idx}")
                if len(actions) <= 1:
                    raise ControlPlaneError("MIN_STEPS", "工作流至少需要保留 1 个步骤")
                actions.pop(idx)
                affected.add(max(0, idx - 1))

            elif op == "move_step":
                src = int(raw_op["from_index"])
                dst = int(raw_op["to_index"])
                if not (0 <= src < len(actions)) or not (0 <= dst < len(actions)):
                    raise ControlPlaneError("INDEX_OUT_OF_RANGE", "move_step index out of range")
                item = actions.pop(src)
                actions.insert(dst, item)
                affected.update({src, dst})

            elif op == "update_metadata":
                fields = raw_op.get("fields") or {}
                if not isinstance(fields, dict):
                    raise ControlPlaneError("INVALID_OP", "update_metadata requires fields dict")
                allowed_meta = {"name", "parameters", "entry_check", "completion_check", "policy"}
                for key, val in fields.items():
                    if key not in allowed_meta:
                        raise ControlPlaneError(
                            "FORBIDDEN_FIELD", f"metadata field {key!r} cannot be patched directly"
                        )
                    if key == "policy" and isinstance(val, dict):
                        if val.get("allow_side_effect_retry") is True:
                            raise ControlPlaneError(
                                "SIDE_EFFECT_GUARD", "策略严禁开启 allow_side_effect_retry=true"
                            )
                        if val.get("auto_publish_repair") is True:
                            raise ControlPlaneError(
                                "HUMAN_ONLY_GATE", "严禁开启 auto_publish_repair=true"
                            )
                        merged_policy = dict(new_meta.get("policy") or {})
                        merged_policy.update(val)
                        new_meta["policy"] = merged_policy
                    else:
                        new_meta[key] = val
            else:
                raise ControlPlaneError("UNSUPPORTED_OP", f"unsupported patch op: {op!r}")

        new_macro["actions"] = actions
        return new_meta, new_macro, sorted(affected)

    def _validate_in_memory(
        self, workflow_id: str, metadata: Dict[str, Any], macro: Dict[str, Any]
    ) -> Dict[str, Any]:
        return self.registry.validate_definition(workflow_id, metadata, macro).as_dict()

    def preview_patch(
        self,
        workflow_id: str,
        version: int,
        operations: List[Dict[str, Any]],
        *,
        actor: str = "tester",
        revision: str | None = None,
    ) -> Dict[str, Any]:
        source = self.registry.inspect(workflow_id, version)
        if source.get("status") != "draft":
            raise ControlPlaneError(
                "IMMUTABLE_VERSION",
                f"版本 v{version} 状态为 {source.get('status')!r}，已发布版本严格不可变，请先新建草稿。",
                status_code=409,
            )
        macro = self.registry._read_json(Path(source["macro_path"]))
        meta_clean = {k: v for k, v in source.items() if k != "macro_path"}
        current_revision = self.registry.definition_revision(meta_clean, macro)
        if revision is not None and revision != current_revision:
            raise ControlPlaneError("REVISION_CONFLICT", "草稿已变化，请刷新后重新预览", status_code=409)
        new_meta, new_macro, affected = self._apply_operations_in_memory(
            workflow_id, meta_clean, macro, operations
        )
        validation = self._validate_in_memory(workflow_id, new_meta, new_macro)
        cap_names = workflow_capability_names(workflow_id, new_meta)
        action_specs = resolve_capabilities(cap_names).actions
        nodes = [
            describe_step_card(i, act, action_specs)
            for i, act in enumerate(new_macro.get("actions") or [])
        ]
        diff = self._compute_semantic_diff(
            workflow_id,
            base_version=version,
            base_meta=meta_clean,
            base_actions=macro.get("actions") or [],
            target_version=version,
            target_meta=new_meta,
            target_actions=new_macro.get("actions") or [],
        )
        return {
            "actor": actor,
            "revision": current_revision,
            "valid": validation["valid"],
            "validation": validation,
            "affected_indices": affected,
            "nodes": nodes,
            "branches": describe_branches(new_macro["actions"]),
            "diff": diff,
            "operations": operations,
        }

    def apply_patch(
        self,
        workflow_id: str,
        version: int,
        operations: List[Dict[str, Any]],
        *,
        actor: str = "tester",
        revision: str | None = None,
        rationale: str = "",
    ) -> Dict[str, Any]:
        """Apply a reviewed patch to the same version and revision."""
        with self.registry.edit_lock(workflow_id):
            source = self.registry.inspect(workflow_id, version)
            if source.get("status") != "draft":
                raise ControlPlaneError(
                    "IMMUTABLE_VERSION",
                    f"版本 v{version} 状态为 {source.get('status')!r}，已发布版本严格不可变，请先新建草稿。",
                    status_code=409,
                )
            macro_path = Path(source["macro_path"])
            wf_path = macro_path.with_name("workflow.json")
            macro = self.registry._read_json(macro_path)
            meta_clean = {k: v for k, v in source.items() if k != "macro_path"}
            current_revision = self.registry.definition_revision(meta_clean, macro)
            if revision is not None and revision != current_revision:
                raise ControlPlaneError("REVISION_CONFLICT", "草稿已变化，请刷新后重新预览", status_code=409)
            new_meta, new_macro, affected = self._apply_operations_in_memory(
                workflow_id, meta_clean, macro, operations
            )
            validation = self._validate_in_memory(workflow_id, new_meta, new_macro)
            if not validation["valid"]:
                raise ControlPlaneError(
                    "VALIDATION_FAILED",
                    "草稿校验失败：" + "; ".join(validation["errors"]),
                )
            history = list(new_meta.get("draft_history") or [])
            history.append(
                {
                    "ts": time.time(),
                    "actor": actor,
                    "rationale": rationale or f"applied {len(operations)} patch operation(s)",
                    "affected_indices": affected,
                }
            )
            new_meta["draft_history"] = history[-50:]
            baseline = macro_path.with_name("studio_baseline.json")
            if version == 1 and not baseline.exists():
                self.registry._write_json(baseline, {"metadata": meta_clean, "macro": macro})
            self.registry._write_json(macro_path, new_macro)
            self.registry._write_json(wf_path, new_meta)
            return {
                "workflow": self.get_workflow(workflow_id, version),
                "affected_indices": affected,
                "diff": self.semantic_diff(workflow_id, version),
            }

    def semantic_diff(
        self, workflow_id: str, version: int, base_version: Optional[int] = None
    ) -> Dict[str, Any]:
        target_meta = self.registry.inspect(workflow_id, version)
        target_macro = self.registry._read_json(Path(target_meta["macro_path"]))
        base_meta, base_macro = self._comparison_base(workflow_id, target_meta, base_version)
        return self._compute_semantic_diff(
            workflow_id,
            base_version=int(base_meta["version"]),
            base_meta=base_meta,
            base_actions=base_macro.get("actions") or [],
            target_version=version,
            target_meta=target_meta,
            target_actions=target_macro.get("actions") or [],
        )

    def _comparison_base(
        self, workflow_id: str, target_meta: Dict[str, Any], base_version: int | None
    ) -> tuple[Dict[str, Any], Dict[str, Any]]:
        version = int(target_meta["version"])
        if base_version is None:
            baseline = Path(target_meta["macro_path"]).with_name("studio_baseline.json")
            if baseline.is_file():
                snapshot = self.registry._read_json(baseline)
                return snapshot["metadata"], snapshot["macro"]
            parent = target_meta.get("parent_version")
            active = self._active_version(workflow_id)
            base_version = int(parent or active or version)
        meta = self.registry.inspect(workflow_id, base_version)
        return meta, self.registry._read_json(Path(meta["macro_path"]))

    def _compute_semantic_diff(
        self,
        workflow_id: str,
        *,
        base_version: int,
        base_meta: Dict[str, Any],
        base_actions: List[Dict[str, Any]],
        target_version: int,
        target_meta: Dict[str, Any],
        target_actions: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        cap_names = workflow_capability_names(workflow_id, target_meta)
        action_specs = resolve_capabilities(cap_names).actions

        base_by_id = {
            str(a.get("step_id") or f"idx_{i}"): (i, a) for i, a in enumerate(base_actions)
        }
        target_by_id = {
            str(a.get("step_id") or f"idx_{i}"): (i, a) for i, a in enumerate(target_actions)
        }

        changes: List[Dict[str, Any]] = []
        summary_lines: List[str] = []
        step_statuses: Dict[int, str] = {}

        base_order = {sid: idx for idx, sid in enumerate(key for key in base_by_id if key in target_by_id)}
        target_order = {sid: idx for idx, sid in enumerate(key for key in target_by_id if key in base_by_id)}
        for idx, act in enumerate(target_actions):
            sid = str(act.get("step_id") or f"idx_{idx}")
            title = str(act.get("label") or act.get("intent") or action_name(act))
            if sid not in base_by_id:
                step_statuses[idx] = "added"
                line = f"新增步骤 {idx + 1} [{title}]（类型：{action_name(act)}）"
                if action_name(act) == BRANCH_ACTION:
                    line += f"，否则入口 {act.get('else_step_id')}，汇合步骤 {act.get('join_step_id')}"
                summary_lines.append(line)
                changes.append({"index": idx, "step_id": sid, "change": "added", "summary": line})
                continue

            old_idx, old_act = base_by_id[sid]
            old_act = redact({**old_act, "step_id": sid})
            act = redact({**act, "step_id": sid})
            reordered = base_order[sid] != target_order[sid]
            if old_act == act and not reordered:
                step_statuses[idx] = "unchanged"
                continue

            step_statuses[idx] = "modified"
            parts: List[str] = []
            if reordered:
                parts.append(f"顺序从第 {old_idx + 1} 步移至第 {idx + 1} 步")

            old_vals = _expected_values_of(old_act)
            new_vals = _expected_values_of(act)
            if old_vals != new_vals:
                added = [v for v in new_vals if v not in old_vals]
                removed = [v for v in old_vals if v not in new_vals]
                if added:
                    parts.append(f"允许状态新增 {len(added)} 项（{'、'.join(added)}）")
                if removed:
                    parts.append(f"移除 {len(removed)} 项（{'、'.join(removed)}）")

            for key, label_zh in (
                ("timeout_s", "只读超时"),
                ("status_wait_seconds", "状态等待"),
                ("max_refreshes", "只读刷新上限"),
                ("refresh_retries", "刷新重试上限"),
                ("cardinality", "多目标策略"),
                ("target_key", "目标标识"),
                ("condition", "分支条件"),
                ("else_step_id", "否则入口"),
                ("join_step_id", "汇合步骤"),
                ("text", "输入文本"),
                ("label", "步骤名称"),
            ):
                if old_act.get(key) != act.get(key):
                    parts.append(f"{label_zh}：{old_act.get(key)!r} → {act.get(key)!r}")

            if old_act.get("scope") != act.get("scope"):
                parts.append("定位作用域边界已调整")
            if old_act.get("page_anchors") != act.get("page_anchors"):
                parts.append("页面锚点已调整")
            if old_act.get("selector") != act.get("selector"):
                parts.append("控件选择器已调整")
            if not parts:
                parts.append("步骤配置已更新")

            guard_preserved = (
                old_act.get("page_anchors") == act.get("page_anchors")
                and old_act.get("scope") == act.get("scope")
                and is_high_risk_action(old_act, action_specs)
                == is_high_risk_action(act, action_specs)
            )
            tail = "；页面锚点、防旧单作用域与副作用边界均未变更" if guard_preserved else ""
            line = f"步骤 {idx + 1} [{title}]：{'，'.join(parts)}{tail}"
            summary_lines.append(line)
            changes.append(
                {
                    "index": idx,
                    "step_id": sid,
                    "change": "modified",
                    "summary": line,
                    "before_expected": old_vals,
                    "after_expected": new_vals,
                }
            )

        for sid, (old_idx, old_act) in base_by_id.items():
            if sid not in target_by_id:
                title = str(old_act.get("label") or old_act.get("intent") or action_name(old_act))
                line = f"删除原步骤 {old_idx + 1} [{title}]"
                summary_lines.append(line)
                changes.append({"index": old_idx, "step_id": sid, "change": "removed", "summary": line})

        for field, label in (
            ("name", "工作流名称"), ("parameters", "参数定义"), ("policy", "执行策略"),
            ("entry_check", "入口检查"), ("completion_check", "完成检查"),
        ):
            before, after = redact(base_meta.get(field)), redact(target_meta.get(field))
            if before == after:
                continue
            if isinstance(before, dict) and isinstance(after, dict):
                changed = [key for key in {**before, **after} if before.get(key) != after.get(key)]
                detail = "，".join(f"{key} {before.get(key)!r} → {after.get(key)!r}" for key in changed)
            else:
                detail = f"{before!r} → {after!r}"
            summary_lines.append(f"{label}：{detail}")

        return {
            "workflow_id": workflow_id,
            "base_version": base_version,
            "target_version": target_version,
            "has_changes": bool(summary_lines),
            "summary": (
                "；".join(summary_lines)
                if summary_lines
                else f"v{target_version} 与 v{base_version} 相比无业务规则变更。"
            ),
            "summary_lines": summary_lines,
            "changes": changes,
            "step_statuses": step_statuses,
        }

    def simulate_assertion(
        self,
        workflow_id: str,
        version: int,
        step_index: int,
        *,
        base_version: Optional[int] = None,
        custom_cases: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Run deterministic simulation against an assertion or conditional step."""
        target_meta = self.registry.inspect(workflow_id, version)
        target_macro = self.registry._read_json(Path(target_meta["macro_path"]))
        actions = target_macro.get("actions") or []
        if not (0 <= step_index < len(actions)):
            raise ControlPlaneError("INDEX_OUT_OF_RANGE", f"step index out of range: {step_index}")
        action = actions[step_index]
        kind = action_name(action)
        if kind not in {"assert_scoped_field", "verify_order_status", BRANCH_ACTION}:
            raise ControlPlaneError(
                "NOT_AN_ASSERTION",
                f"步骤 {step_index + 1} ({kind}) 不是可模拟的断言或条件节点",
            )

        def render_for_simulation(raw: Dict[str, Any], meta: Dict[str, Any]) -> Dict[str, Any]:
            defaults = {
                name: spec["default"] if isinstance(spec, dict) and "default" in spec else f"SAMPLE_{name}"
                for name, spec in (meta.get("parameters") or {}).items()
            }
            return self.registry.render_actions([raw], defaults)[0]

        def evaluate(rendered: Dict[str, Any], state: Dict[str, Any] | None) -> AssertionVerdict:
            if action_name(rendered) == "assert_scoped_field":
                return evaluate_scoped_assertion(rendered, state)
            if action_name(rendered) == BRANCH_ACTION:
                choice, reason = evaluate_branch(rendered["condition"], state)
                return AssertionVerdict(choice is not None, choice.upper() if choice else "BRANCH_UNDETERMINED", reason)

            from mobilerun.capabilities.broker_inspection.actions import observe_order_status

            if not state or not state.get("nodes"):
                return AssertionVerdict(False, "OBSERVATION_UNAVAILABLE", "UI observation unavailable")
            expected, targets, target_nodes, matches, candidates = observe_order_status(rendered, state)
            code = "PASS" if matches else "NOT_FOUND" if targets and not target_nodes else "VALUE_MISMATCH"
            return AssertionVerdict(
                bool(matches), code, f"Expected status: {expected!r}",
                observed_value=" | ".join(matches or candidates) or None,
            )

        eval_target = render_for_simulation(action, target_meta)
        base_meta, base_macro = self._comparison_base(workflow_id, target_meta, base_version)
        step_id = action.get("step_id") or f"idx_{step_index}"
        base_action = next(
            (
                item for index, item in enumerate(base_macro.get("actions") or [])
                if (item.get("step_id") or f"idx_{index}") == step_id and action_name(item) == kind
            ),
            None,
        )
        eval_base = render_for_simulation(base_action, base_meta) if base_action else None

        fixture_action = eval_target
        if kind == "verify_order_status":
            targets = _expected_values_of({"expected_values": eval_target.get("target_texts")})
            fixture_action = {
                "target_key": targets[0] if targets else "",
                "expected_values": _expected_values_of(eval_target),
            }
        if custom_cases is not None:
            cases = custom_cases
        elif kind == BRANCH_ACTION:
            condition = eval_target["condition"]
            phone = {"package": condition["package"]}
            anchor, selector = condition["page_anchor"], condition["selector"]
            nodes = [anchor] if anchor == selector else [anchor, selector]
            cases = [
                {"id": "found", "title": "页面锚点和目标可见", "state": {"phone_state": phone, "nodes": nodes}},
                {"id": "absent", "title": "仅页面锚点可见", "state": {"phone_state": phone, "nodes": [anchor]}},
                {"id": "unavailable", "title": "页面观测不可用", "state": {"phone_state": phone, "nodes": []}},
            ]
        else:
            cases = self._build_default_sim_cases(fixture_action)
        results: List[Dict[str, Any]] = []
        for case in cases:
            state = case.get("state")
            r_base = evaluate(eval_base, state) if eval_base else None
            r_target = evaluate(eval_target, state)
            results.append(
                {
                    "id": case.get("id") or "case",
                    "tag": case.get("tag") or "自定义样例",
                    "title": case.get("title") or "",
                    "base": r_base.as_dict() if r_base else None,
                    "target": r_target.as_dict(),
                    "behavior_changed": r_base is not None and r_base.failure_code != r_target.failure_code,
                }
            )
        return {
            "workflow_id": workflow_id,
            "base_version": int(base_meta["version"]),
            "target_version": version,
            "step_index": step_index,
            "cases": results,
        }

    @staticmethod
    def _build_default_sim_cases(action: Dict[str, Any]) -> List[Dict[str, Any]]:
        pkg = action.get("page_package") or "com.example.app"
        anchors = action.get("page_anchors") or []
        scope = action.get("scope") or {}
        below_sel = scope.get("below") if isinstance(scope.get("below"), dict) else {}
        above_sel = scope.get("above") if isinstance(scope.get("above"), dict) else {}
        field_sel = action.get("field_selector") if isinstance(action.get("field_selector"), dict) else {}
        key = str(action.get("target_key") or "ITEM-001")
        if "{{" in key:
            key = "SF1234567890"
        vals = _expected_values_of(action)
        primary_val = vals[-1] if vals else "正常"
        sample_pass_val = primary_val.replace("(*)", "(示例站点)")

        def _make_node(sel: Dict[str, Any], y: int, fallback_text: str = "") -> Dict[str, Any]:
            n = {
                "resource_id": sel.get("resource_id") or "",
                "text": sel.get("text") or fallback_text,
                "content_description": sel.get("content_description") or "",
                "bounds": {"left": 40, "top": y - 20, "right": 1000, "bottom": y + 20, "center_y": y},
            }
            return n

        def _header_nodes() -> List[Dict[str, Any]]:
            out = []
            seen_ids: set[str] = set()
            y = 140
            if below_sel:
                merged_below = dict(below_sel)
                for anchor in anchors:
                    if isinstance(anchor, dict) and (
                        anchor == below_sel
                        or (
                            below_sel.get("resource_id")
                            and anchor.get("resource_id") == below_sel.get("resource_id")
                        )
                    ):
                        merged_below.update(anchor)
                out.append(_make_node(merged_below, y, "查询结果"))
                if merged_below.get("resource_id"):
                    seen_ids.add(str(merged_below["resource_id"]))
                y += 40
            for anchor in anchors:
                if not isinstance(anchor, dict):
                    continue
                rid = str(anchor.get("resource_id") or "")
                if rid and rid in seen_ids:
                    continue
                if anchor == below_sel:
                    continue
                out.append(_make_node(anchor, y, str(anchor.get("text") or "页面标题")))
                if rid:
                    seen_ids.add(rid)
                y += 40
            if above_sel:
                out.append(_make_node(above_sel, 700, "历史归档"))
            return out

        def _row_nodes(y: int, status_text: str, row_key: str = key) -> List[Dict[str, Any]]:
            key_node = {
                "resource_id": (action.get("item_selector") or {}).get("resource_id") or f"{pkg}:id/row_key",
                "text": row_key,
                "bounds": {"left": 60, "top": y - 20, "right": 500, "bottom": y + 20, "center_y": y},
            }
            val_node = _make_node(field_sel, y, status_text)
            val_node["text"] = status_text
            val_node["bounds"] = {
                "left": 560, "top": y - 20, "right": 980, "bottom": y + 20, "center_y": y
            }
            return [key_node, val_node]

        cases = [
            {
                "id": "pos_primary",
                "tag": "正例 · 允许规则命中",
                "title": f"结果区唯一匹配 {key}，状态为「{sample_pass_val}」",
                "state": {
                    "phone_state": {"package": pkg},
                    "nodes": [*_header_nodes(), *_row_nodes(320, sample_pass_val)],
                },
            },
            {
                "id": "neg_stale_history",
                "tag": "反例 · 历史旧单隔离",
                "title": f"结果区为空，仅历史分隔栏下方存在旧记录「{sample_pass_val}」",
                "state": {
                    "phone_state": {"package": pkg},
                    "nodes": [
                        *_header_nodes(),
                        *_row_nodes(880, sample_pass_val, row_key=key if above_sel else "OLD-ITEM-999"),
                    ],
                },
            },
            {
                "id": "neg_wrong_page",
                "tag": "反例 · 错页 / 包名不符",
                "title": "页面停留在其他页面或未进入目标页面锚点",
                "state": {
                    "phone_state": {"package": "com.other.launcher"},
                    "nodes": [_make_node({"text": "桌面"}, 300, "桌面")],
                },
            },
            {
                "id": "neg_ambiguous",
                "tag": "反例 · 结果区多目标",
                "title": f"结果区同时出现 2 条包含 {key} 的记录",
                "state": {
                    "phone_state": {"package": pkg},
                    "nodes": [
                        *_header_nodes(),
                        *_row_nodes(300, "异常件"),
                        *_row_nodes(520, sample_pass_val),
                    ],
                },
            },
            {
                "id": "neg_value_mismatch",
                "tag": "反例 · 真实业务值不符",
                "title": f"结果区唯一匹配 {key}，但状态为「异常-超时未处理」",
                "state": {
                    "phone_state": {"package": pkg},
                    "nodes": [*_header_nodes(), *_row_nodes(320, "异常-超时未处理")],
                },
            },
            {
                "id": "neg_obs_dark",
                "tag": "反例 · 观测通道不可用",
                "title": "Portal 返回 0 个节点（通道降级/卡死）",
                "state": {"phone_state": {"package": pkg}, "nodes": []},
            },
        ]
        return cases

    def publish(
        self,
        workflow_id: str,
        version: int,
        *,
        review_note: str = "",
        actor: str = "tester",
        revision: str | None = None,
    ) -> Dict[str, Any]:
        """Publish a validated revision and record the operator's review."""
        if actor == "agent":
            raise ControlPlaneError("HUMAN_ONLY_GATE", "工作流发布需要人工审阅", status_code=403)
        try:
            self.registry.activate(
                workflow_id, version=version, review_note=review_note, actor=actor, revision=revision,
            )
        except RevisionConflict as exc:
            raise ControlPlaneError("REVISION_CONFLICT", str(exc), status_code=409) from exc
        except (ValueError, FileNotFoundError) as exc:
            raise ControlPlaneError("PUBLISH_FAILED", str(exc)) from exc
        return self.get_workflow(workflow_id, version)

    def rollback(
        self,
        workflow_id: str,
        target_version: int,
        *,
        reason: str = "",
        actor: str = "tester",
    ) -> Dict[str, Any]:
        """Move the active pointer to a previously published, valid version."""
        if actor == "agent":
            raise ControlPlaneError("HUMAN_ONLY_GATE", "工作流回滚需要人工确认", status_code=403)
        with self.registry.edit_lock(workflow_id):
            previous_active = self._active_version(workflow_id)
            metadata = self.registry.inspect(workflow_id, target_version)
            if metadata.get("status") != "active":
                raise ControlPlaneError("UNPUBLISHED_VERSION", "只能回滚至已发布的版本", status_code=409)
            report = self.registry.validate(workflow_id, target_version)
            if not report.valid:
                raise ControlPlaneError("VALIDATION_FAILED", "目标回滚版本校验未通过：" + "；".join(report.errors))
            self.registry.set_active_pointer(workflow_id, target_version)
            self.registry.append_governance_event(
                workflow_id,
                {
                    "event": "rollback",
                    "from_version": previous_active,
                    "to_version": int(target_version),
                    "actor": actor,
                    "reason": reason,
                },
            )
            return self.get_workflow(workflow_id, target_version)

    def list_runs(self, workflow_id: str, *, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        runs_dir = self.registry._workflow_dir(workflow_id) / "runs"
        dirs = list_run_dirs(runs_dir, evidence="manifest.json")
        out: List[Dict[str, Any]] = []
        for run_dir in dirs[::-1][:limit]:
            try:
                manifest = self.registry._read_json(run_dir / "manifest.json")
            except (OSError, json.JSONDecodeError):
                continue
            result = {}
            result_file = run_dir / "result.json"
            if result_file.is_file():
                try:
                    result = self.registry._read_json(result_file)
                except (OSError, json.JSONDecodeError):
                    pass
            out.append(
                {
                    "run_id": manifest.get("run_id") or run_dir.name,
                    "workflow_version": manifest.get("workflow_version"),
                    "draft_validation": bool(manifest.get("draft_validation")),
                    "device": manifest.get("device"),
                    "broker_name": (manifest.get("parameters") or {}).get("broker_name"),
                    "started_at": manifest.get("started_at"),
                    "finished_at": manifest.get("finished_at"),
                    "status": result.get("status") or manifest.get("status") or "RUNNING",
                    "steps_completed": result.get("steps_completed", 0),
                    "total_steps": result.get("total_steps", 0),
                    "llm_calls": result.get("llm_calls", 0),
                    "recovery_attempts": result.get("recovery_attempts", 0),
                    "failure_reason": result.get("failure_reason"),
                    "failure_code": (result.get("details") or {}).get("failure_code"),
                }
            )
        return out

    def get_run_detail(self, workflow_id: str, run_id: str) -> Dict[str, Any]:
        runs_dir = self.registry._workflow_dir(workflow_id) / "runs"
        run_dir = find_run_dir(runs_dir, run_id)
        if run_dir is None:
            raise ControlPlaneError("NOT_FOUND", f"run {run_id!r} not found", status_code=404)
        manifest = self.registry._read_json(run_dir / "manifest.json")
        result_file = run_dir / "result.json"
        result = self.registry._read_json(result_file) if result_file.is_file() else {}
        events = self.registry._read_journal(run_dir / "journal.jsonl")

        steps: Dict[int, Dict[str, Any]] = {}
        for ev in events:
            et = ev.get("event")
            idx = ev.get("index") if ev.get("index") is not None else ev.get("step_index")
            if idx is None and et in {
                "scoped_assertion", "order_status_verification", "order_quantity_verification"
            }:
                idx = max(steps.keys(), default=0)
            if idx is None:
                continue
            idx = int(idx)
            rec = steps.setdefault(
                idx,
                {
                    "index": idx,
                    "status": "PENDING",
                    "action_type": ev.get("action_type"),
                    "failure_code": None,
                    "reason": None,
                    "observed_value": None,
                    "expected_values": None,
                    "screenshots": {},
                    "recovered": False,
                    "recoveries": [],
                },
            )
            if et == "step":
                rec["status"] = ev.get("status", rec["status"])
                rec["action_type"] = ev.get("action_type") or rec["action_type"]
                if ev.get("failure_code"):
                    rec["failure_code"] = ev["failure_code"]
                if ev.get("reason"):
                    rec["reason"] = ev["reason"]
            elif et == "branch_decision":
                rec["branch_taken"] = ev.get("taken")
                rec["reason"] = ev.get("reason")
                if ev.get("screenshot_path"):
                    rec["screenshots"]["branch"] = ev["screenshot_path"]
            elif et == "observation":
                phase = ev.get("phase") or "pre"
                if ev.get("screenshot_path"):
                    rec["screenshots"][phase] = ev["screenshot_path"]
            elif et == "divergence":
                if ev.get("screenshot_path"):
                    rec["screenshots"]["divergence"] = ev["screenshot_path"]
                rec["reason"] = ev.get("reason") or rec["reason"]
            elif et == "recovery_verified" and ev.get("verified"):
                rec["recovered"] = True
            elif et == "recovery_action" and ev.get("screenshot_path"):
                rec["screenshots"]["recovery"] = ev["screenshot_path"]
            elif et == "order_quantity_verification":
                rec["observed_value"] = f"{ev['quantity']} 股" + (
                    f"（配置 {ev['requested']} 股，可买 {ev['affordable']} 股）" if ev["affordable"] else ""
                )
            elif et == "scoped_assertion":
                rec["failure_code"] = ev.get("failure_code")
                rec["reason"] = ev.get("reason")
                rec["observed_value"] = ev.get("observed_value")
                rec["expected_values"] = ev.get("expected_values")
            elif et == "manual_review_required":
                rec["reason"] = ev.get("reason")
                if ev.get("screenshot_path"):
                    rec["screenshots"]["manual-review"] = ev["screenshot_path"]
            elif et == "order_status_verification":
                rec["expected_values"] = ev.get("expected_statuses")
                obs_list = ev.get("observed_statuses") or ev.get("observed_candidates") or []
                rec["observed_value"] = obs_list[0] if obs_list else None
                rec["failure_code"] = "PASS" if ev.get("verified") else (
                    "VALUE_MISMATCH" if ev.get("target_found") else "NOT_FOUND"
                )

        for session in describe_recoveries(events):
            steps[session["index"]]["recoveries"].append(session)

        return {
            "run_id": run_id,
            "workflow_id": workflow_id,
            "manifest": manifest,
            "result": result,
            "steps": [steps[k] for k in sorted(steps.keys())],
        }

    def resolve_artifact_path(self, workflow_id: str, run_id: str, rel_path: str) -> Path:
        runs_dir = self.registry._workflow_dir(workflow_id) / "runs"
        run_dir = find_run_dir(runs_dir, run_id)
        if run_dir is None:
            raise ControlPlaneError("NOT_FOUND", f"run {run_id!r} not found", status_code=404)
        base = run_dir.resolve()
        candidate = (base / rel_path).resolve()
        screenshots = base / "artifacts" / "screenshots"
        if (
            not candidate.is_relative_to(screenshots)
            or candidate.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}
            or not candidate.is_file()
        ):
            raise ControlPlaneError("NOT_FOUND", "artifact not found", status_code=404)
        return candidate

    @staticmethod
    async def list_devices() -> List[Dict[str, Any]]:
        try:
            from async_adbutils import adb

            devices = await adb.list()
            return [
                {"serial": getattr(d, "serial", str(d)), "state": getattr(d, "state", "device")}
                for d in devices
            ]
        except Exception as exc:
            return [{"serial": "", "state": "unavailable", "error": str(exc)}]

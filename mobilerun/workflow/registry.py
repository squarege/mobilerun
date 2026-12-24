"""Versioned workflow sidecar registry built around native Macro v2 files."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from filelock import FileLock, Timeout

from mobilerun.capabilities import resolve_capabilities, workflow_capability_names
from mobilerun.macro.action_spec import action_name, is_high_risk_action
from mobilerun.macro.branches import BRANCH_ACTION, compile_branches
from mobilerun.macro.contracts import RunResult
from mobilerun.macro.recovery_context import redact, step_intent
from mobilerun.macro.replay import MacroPlayer, replay_driver_healthy
from mobilerun.macro.state import MACRO_SCHEMA_VERSION
from mobilerun.workflow.report import generate_report
from mobilerun.workflow.run_paths import (
    BROKER_WORKFLOW_ID,
    INSPECTION_TZ,
    find_run_dir,
    list_run_dirs,
)

_SAFE_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
logger = logging.getLogger(__name__)


class RevisionConflict(ValueError):
    """The workflow definition has changed since the operator reviewed it."""


@dataclass(frozen=True)
class ValidationReport:
    workflow_id: str
    version: int
    valid: bool
    errors: list[str]
    warnings: list[str]
    action_count: int = 0

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


class WorkflowRegistry:
    def __init__(self, root: str | Path = "workflows"):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _workflow_dir(self, workflow_id: str) -> Path:
        self._check_id(workflow_id)
        return self.root / workflow_id

    @staticmethod
    def _check_id(workflow_id: str) -> None:
        if not _SAFE_ID.fullmatch(workflow_id):
            raise ValueError("workflow_id must contain only letters, numbers, '.', '_' or '-'.")

    def import_macro(
        self,
        source_macro: str | Path,
        *,
        workflow_id: str,
        name: Optional[str] = None,
        platform: str = "android",
        parameters: Optional[Dict[str, Any]] = None,
        capabilities: list[str] | None = None,
    ) -> Dict[str, Any]:
        selection = {} if capabilities is None else {"capabilities": capabilities}
        names = workflow_capability_names(workflow_id, selection)
        resolve_capabilities(names)
        source = Path(source_macro)
        if source.is_dir():
            source = source / "macro.json"
        if not source.exists():
            raise FileNotFoundError(source)
        macro = json.loads(source.read_text(encoding="utf-8"))
        if macro.get("macro_schema_version") != MACRO_SCHEMA_VERSION:
            raise ValueError("Only Macro schema v2 can be imported")

        workflow_dir = self._workflow_dir(workflow_id)
        version = self._next_version(workflow_dir)
        version_dir = workflow_dir / "versions" / f"{version:04d}"
        version_dir.mkdir(parents=True, exist_ok=False)
        for action in macro.get("actions", []):
            if isinstance(action, dict):
                action.setdefault("intent", step_intent(redact(action)))
                action.setdefault("notes", "")
                action.setdefault("recovery_notes", [])
        self._write_json(version_dir / "macro.json", macro)
        metadata = {
            "workflow_schema": 1,
            "id": workflow_id,
            "name": name or macro.get("description") or workflow_id,
            "source_macro": str(source),
            "platform": platform,
            "status": "draft",
            "version": version,
            "parameters": parameters or {},
            "capabilities": names,
            "entry_check": {},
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
        }
        self._write_json(version_dir / "workflow.json", metadata)
        return metadata

    def inspect(self, workflow_id: str, version: Optional[int] = None) -> Dict[str, Any]:
        version_dir = self._version_dir(workflow_id, version)
        metadata = self._read_json(version_dir / "workflow.json")
        metadata["macro_path"] = str(version_dir / "macro.json")
        return metadata

    def list(self) -> list[Dict[str, Any]]:
        workflows = []
        for directory in sorted(self.root.iterdir()):
            if not directory.is_dir():
                continue
            try:
                metadata = self.inspect(directory.name)
            except (FileNotFoundError, ValueError, json.JSONDecodeError):
                continue
            workflows.append(metadata)
        return workflows

    def validate(self, workflow_id: str, version: Optional[int] = None) -> ValidationReport:
        metadata = self.inspect(workflow_id, version)
        version = int(metadata["version"])
        macro_path = Path(metadata["macro_path"])
        try:
            macro = json.loads(macro_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return ValidationReport(workflow_id, version, False, [str(exc)], [], 0)

        return self.validate_definition(workflow_id, metadata, macro)

    def validate_definition(
        self, workflow_id: str, metadata: Dict[str, Any], macro: Dict[str, Any]
    ) -> ValidationReport:
        """Validate the same workflow definition before editing, publishing, or running it."""
        version = int(metadata["version"])
        errors: list[str] = []
        warnings: list[str] = []
        try:
            action_specs = resolve_capabilities(workflow_capability_names(workflow_id, metadata)).actions
        except ValueError as exc:
            return ValidationReport(workflow_id, version, False, [str(exc)], [], 0)

        completion_check = metadata.get("completion_check") or {}
        if not isinstance(completion_check, dict):
            errors.append("completion_check must be an object")
        elif completion_check and completion_check.get("type") not in {
            "ui_selector_exists",
            "package",
        }:
            errors.append(f"unsupported completion check: {completion_check.get('type')!r}")

        actions = macro.get("actions")
        if not isinstance(actions, list) or not actions:
            errors.append("macro must contain a non-empty actions list")
            actions = []
        if macro.get("macro_schema_version") != MACRO_SCHEMA_VERSION:
            errors.append("macro schema version is not supported")

        for index, action in enumerate(actions):
            if not isinstance(action, dict):
                errors.append(f"step {index}: action must be an object")
                continue
            action_type = action_name(action)
            if action_type == BRANCH_ACTION:
                if is_high_risk_action(action, action_specs):
                    errors.append(f"step {index}: a conditional step only observes UI state")
                continue
            spec = action_specs.get(action_type)
            if spec is None:
                errors.append(f"step {index}: unsupported action type {action_type!r} for enabled capabilities")
            else:
                for field in spec.required_fields:
                    if not action.get(field):
                        errors.append(f"step {index}: {action_type} requires {field}")
            if action_type == "assert_scoped_field":
                op = action.get("expect_op") or "wildcard_in_set"
                if op not in ("wildcard_in_set", "in_set", "equals", "contains", "regex", "number_range"):
                    errors.append(f"step {index}: unsupported assertion operation {op!r}")
                elif op == "number_range":
                    if action.get("min_value") is None and action.get("max_value") is None:
                        errors.append(f"step {index}: number_range requires at least one bound")
                elif not (action.get("expected_values") or action.get("status_texts")):
                    errors.append(f"step {index}: assert_scoped_field requires expected_values")
            if "pre_state" not in action:
                errors.append(f"step {index}: missing pre_state")
            elif not isinstance(action["pre_state"], dict):
                errors.append(f"step {index}: pre_state must be an object")
            elif not (action["pre_state"].get("nodes") or action["pre_state"].get("phone_state")):
                warnings.append(f"step {index}: pre_state contains no matchable evidence")
            if action_type == "input_text" and "text" not in action:
                warnings.append(f"step {index}: input_text contains a fixed value")

        if all(isinstance(action, dict) for action in actions):
            try:
                plan = compile_branches(actions)
                if plan.branches and (metadata.get("policy") or {}).get("on_divergence") == "agent":
                    errors.append("branched workflows use stop or scoped recovery on divergence")
            except ValueError as exc:
                errors.append(str(exc))

        return ValidationReport(
            workflow_id=workflow_id,
            version=version,
            valid=not errors,
            errors=errors,
            warnings=warnings,
            action_count=len(actions),
        )

    def activate(
        self, workflow_id: str, *, version: int, review_note: str = "",
        actor: str = "cli-operator", revision: str | None = None,
    ) -> Dict[str, Any]:
        """Validate, record the operator's review, and advance the active pointer."""
        with self.edit_lock(workflow_id):
            metadata = self.inspect(workflow_id, version)
            macro_path = Path(metadata.pop("macro_path"))
            macro = self._read_json(macro_path)
            if revision is not None and revision != self.definition_revision(metadata, macro):
                raise RevisionConflict("工作流已变化，请刷新并重新审阅")
            report = self.validate_definition(workflow_id, metadata, macro)
            if not report.valid:
                raise ValueError("workflow validation failed: " + "; ".join(report.errors))
            if metadata.get("status") != "active":
                metadata.update(
                    status="active", review_note=review_note, published_at=time.time(), published_by=actor,
                )
                self._write_json(macro_path.with_name("workflow.json"), metadata)
            self.set_active_pointer(workflow_id, version)
            self.append_governance_event(
                workflow_id, {"event": "publish", "version": version, "actor": actor, "note": review_note},
            )
            return metadata

    def set_active_pointer(self, workflow_id: str, version: int) -> None:
        """Replace the active pointer while the caller holds the workflow edit lock."""
        self._write_json(
            self._workflow_dir(workflow_id) / "active.json",
            {"workflow_id": workflow_id, "version": version},
        )

    def append_governance_event(self, workflow_id: str, entry: Dict[str, Any]) -> None:
        """Append a publication or rollback decision to the local audit log."""
        with (self._workflow_dir(workflow_id) / "governance.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.time(), **entry}, ensure_ascii=False) + "\n")

    def edit_lock(self, workflow_id: str) -> FileLock:
        """Serialize authoring changes made by Studio and independent CLI processes."""
        self._check_id(workflow_id)
        lock_dir = self.root / ".locks"
        lock_dir.mkdir(exist_ok=True)
        return FileLock(str(lock_dir / f"{workflow_id}.lock"), timeout=5)

    @contextmanager
    def _device_lease(self, serial: str | None) -> Iterator[bool]:
        if serial is None:
            yield True
            return
        key = hashlib.sha256(serial.encode()).hexdigest()
        lock_dir = self.root / ".locks"
        lock_dir.mkdir(exist_ok=True)
        lease = FileLock(str(lock_dir / f"device-{key}.lock"))
        try:
            lease.acquire(timeout=0)
        except Timeout:
            yield False
            return
        try:
            yield True
        finally:
            lease.release()

    @staticmethod
    def definition_revision(metadata: Dict[str, Any], macro: Dict[str, Any]) -> str:
        definition = {key: value for key, value in metadata.items() if key != "macro_path"}
        return hashlib.sha256(
            json.dumps([definition, macro], sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()

    def create_repaired_draft(
        self,
        workflow_id: str,
        *,
        source_version: int,
        operations: list[Dict[str, Any]],
        provenance: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Create the next immutable draft by applying reviewed repair operations."""
        source = self.inspect(workflow_id, source_version)
        macro = self._read_json(Path(source["macro_path"]))
        actions = macro.get("actions", [])
        metadata = {key: value for key, value in source.items() if key != "macro_path"}

        ordered_operations = sorted(
            operations,
            key=lambda operation: int(operation["step_index"]),
            reverse=True,
        )
        for operation in ordered_operations:
            step_index = int(operation["step_index"])
            if step_index < 0 or step_index >= len(actions):
                raise ValueError(f"repair step index is out of range: {step_index}")
            kind = operation.get("op")
            if kind == "insert_action":
                actions.insert(step_index, operation["action"])
            elif kind == "replace_tap_with_selector":
                if actions[step_index].get("action_type") != "tap":
                    raise ValueError(f"step {step_index} is not a coordinate tap")
                replaced = dict(actions[step_index])
                replaced.pop("x", None)
                replaced.pop("y", None)
                replaced["action_type"] = "tap_selector"
                replaced["selector"] = operation["selector"]
                actions[step_index] = replaced
            elif kind == "set_completion_check":
                metadata["completion_check"] = operation["completion_check"]
            else:
                raise ValueError(f"unsupported repair operation: {kind!r}")

        macro["actions"] = actions
        metadata["capabilities"] = workflow_capability_names(workflow_id, source)
        workflow_dir = self._workflow_dir(workflow_id)
        target_version = self._next_version(workflow_dir)
        version_dir = workflow_dir / "versions" / f"{target_version:04d}"
        version_dir.mkdir(parents=True, exist_ok=False)
        metadata.update(
            {
                "status": "draft",
                "version": target_version,
                "created_at": time.time(),
                "repair_provenance": provenance,
            }
        )
        self._write_json(version_dir / "macro.json", macro)
        self._write_json(version_dir / "workflow.json", metadata)
        metadata["macro_path"] = str(version_dir / "macro.json")
        return metadata

    async def run(
        self,
        workflow_id: str,
        *,
        version: Optional[int] = None,
        device_serial: Optional[str] = None,
        on_divergence: Optional[str] = None,
        allow_draft: bool = False,
        recovery_runner=None,
        params: Optional[Dict[str, Any]] = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        config_path: Optional[str] = None,
        run_id: Optional[str] = None,
        expected_revision: str | None = None,
        studio_trial: bool = False,
        trigger: Optional[Dict[str, Any]] = None,
        driver_box: Optional[Dict[str, Any]] = None,
    ) -> RunResult:
        if run_id is not None and not _SAFE_ID.fullmatch(run_id):
            raise ValueError("Invalid run ID.")
        with self.edit_lock(workflow_id):
            metadata = self.inspect(workflow_id, version)
            macro = self._read_json(Path(metadata["macro_path"]))
        revision = self.definition_revision(metadata, macro)
        if expected_revision is not None and revision != expected_revision:
            reason = "工作流已变化，请重新检查后试跑"
            logger.error("🛑 Workflow %s run blocked [BLOCKED]: %s", workflow_id, reason)
            return RunResult(status="BLOCKED", failure_reason=reason)
        if metadata.get("status") != "active":
            if allow_draft and version is not None:
                pass
            else:
                reason = (
                    "workflow version is not active; use an explicit version "
                    "with allow_draft for a validation run"
                )
                logger.error("🛑 Workflow %s run blocked [BLOCKED]: %s", workflow_id, reason)
                return RunResult(
                    status="BLOCKED",
                    failure_reason=reason,
                )
        report = self.validate_definition(workflow_id, metadata, macro)
        if not report.valid:
            reason = "workflow validation failed: " + "; ".join(report.errors)
            logger.error("🛑 Workflow %s run failed [FAILED]: %s", workflow_id, reason)
            return RunResult(
                status="FAILED",
                total_steps=report.action_count,
                failure_reason=reason,
            )
        try:
            params = self._resolve_params(metadata.get("parameters") or {}, params or {})
        except ValueError as exc:
            logger.error("🛑 Workflow %s run failed [FAILED]: %s", workflow_id, exc)
            return RunResult(status="FAILED", failure_reason=str(exc))
        macro["actions"] = self.render_actions(macro.get("actions", []), params)
        capability_names = workflow_capability_names(workflow_id, metadata)
        action_set = resolve_capabilities(capability_names)
        _ = studio_trial
        first_action_type = (macro.get("actions") or [{}])[0].get("action_type")
        last_action_type = (macro.get("actions") or [{}])[-1].get("action_type")

        with self._device_lease(device_serial) as acquired:
            if not acquired:
                reason = "设备正在执行另一个工作流"
                logger.error("🛑 Workflow %s run blocked [BLOCKED]: %s", workflow_id, reason)
                return RunResult(status="BLOCKED", failure_reason=reason)
            workflow_dir = self._workflow_dir(workflow_id)
            runs_dir = workflow_dir / "runs"
            started_at = time.time()
            reserved = run_id is not None
            if run_id is not None:
                run_dir = find_run_dir(runs_dir, run_id)
                if run_dir is None or not (run_dir / "console.log").is_file():
                    raise ValueError(f"Run directory was not reserved for console logging: {run_id}")
            else:
                tz = INSPECTION_TZ if workflow_id == BROKER_WORKFLOW_ID else None
                started = datetime.fromtimestamp(started_at, tz=tz)
                run_id = f"{started:%Y-%m-%d_%H-%M-%S}_{uuid.uuid4().hex[:8]}"
                if workflow_id == BROKER_WORKFLOW_ID:
                    runs_dir /= started.date().isoformat()
                run_dir = runs_dir / run_id
                run_dir.mkdir(parents=True, exist_ok=False)
            log_details = {"console_log": str(run_dir / "console.log")} if reserved else {}
            manifest = {
                "run_id": run_id,
                "workflow_id": workflow_id,
                "workflow_version": int(metadata["version"]),
                "workflow_revision": revision,
                "capabilities": capability_names,
                "device": device_serial,
                "provider": provider,
                "model": model,
                "config_path": config_path,
                "draft_validation": metadata.get("status") == "draft",
                "parameters": {
                    key: value
                    for key, value in params.items()
                    if not any(token in key.lower() for token in ("secret", "password", "token", "key"))
                },
                "started_at": started_at,
                "run_dir": str(run_dir),
                "artifacts_dir": str(run_dir / "artifacts"),
                **({"trigger": dict(trigger)} if trigger else {}),
                **log_details,
            }
            # Claim a reserved directory once, before any device action.
            try:
                with (run_dir / "manifest.json").open("x", encoding="utf-8") as file:
                    json.dump(manifest, file, ensure_ascii=False, indent=2)
                    file.write("\n")
            except FileExistsError as exc:
                raise ValueError(f"Run directory has already been used: {run_dir}") from exc
            policy = metadata.get("policy") or {}
            reused_driver = None
            if driver_box is not None:
                candidate = driver_box.get("driver")
                if candidate is not None:
                    if await replay_driver_healthy(candidate):
                        reused_driver = candidate
                        logger.info("♻️ 复用阶段共享 Portal 连接（跳过重新连接与启动 app）")
                    else:
                        logger.warning("⚠️ 阶段共享 Portal 连接健康检查失败，重新建立连接")
                        driver_box.pop("driver", None)
            player = MacroPlayer(
                device_serial=device_serial,
                action_set=action_set,
                driver=reused_driver,
                capture_step_screenshots=bool(policy.get("capture_step_screenshots", True)),
                delay_between_actions=float(policy.get("delay_between_actions", 1.0)),
                on_mismatch=on_divergence or policy.get("on_divergence", "stop"),
                provider=provider,
                model=model,
                config_path=config_path,
                recovery_runner=recovery_runner,
                state_timeout=float(policy.get("state_timeout", 60)),
                state_threshold=float(policy.get("state_threshold", 0.85)),
                journal_path=str(run_dir / "journal.jsonl"),
                artifacts_dir=str(run_dir / "artifacts"),
                max_recoveries=int(policy.get("max_recoveries", 1)),
                max_recovery_actions=int(policy.get("max_agent_actions_per_recovery", 20)),
                max_recovery_seconds=float(policy.get("max_recovery_seconds", 300)),
                app_package=(metadata.get("entry_check") or {}).get("package"),
                recovery_memory_path=str(workflow_dir / "recovery" / "lessons.jsonl"),
                workflow_context={
                    "id": workflow_id,
                    "name": metadata.get("name"),
                    "version": metadata["version"],
                    "run_id": run_id,
                    "entry_check": metadata.get("entry_check") or {},
                    "completion_check": metadata.get("completion_check") or {},
                    "parameters": manifest["parameters"],
                },
            )
            def _persist_terminal(run_result: RunResult) -> None:
                run_result.details.update(
                    {
                        "run_id": run_id,
                        "run_dir": str(run_dir),
                        "manifest_path": str(run_dir / "manifest.json"),
                        "report_path": str(run_dir / "report.html"),
                        **log_details,
                    }
                )
                self._write_json(run_dir / "result.json", run_result.as_dict())
                manifest.update(
                    {
                        "finished_at": time.time(),
                        "status": run_result.status,
                        "result_path": str(run_dir / "result.json"),
                        "journal_path": str(run_dir / "journal.jsonl"),
                    }
                )
                self._write_json(run_dir / "manifest.json", manifest)

            try:
                if metadata.get("entry_check") and first_action_type != "start_app":
                    logger.info("🔍 Checking entry condition for %s v%s...", workflow_id, metadata["version"])
                    entry_ok, entry_reason = await self._check_completion(player, metadata["entry_check"])
                    if not entry_ok:
                        result = RunResult(
                            status="BLOCKED",
                            total_steps=len(macro.get("actions", [])),
                            failure_reason=entry_reason,
                            journal_path=str(run_dir / "journal.jsonl"),
                        )
                        await player.capture_interruption(result.status, result.failure_reason)
                        _persist_terminal(result)
                        logger.error(
                            "🛑 Workflow %s v%s interrupted at entry_check [%s] (run_id=%s): %s",
                            workflow_id,
                            metadata["version"],
                            result.status,
                            run_id,
                            entry_reason,
                        )
                        return result
                result = await player.replay_macro_result(macro)
                if result.success and metadata.get("completion_check") and last_action_type != "stop_app":
                    logger.info("🔍 Checking completion condition for %s v%s...", workflow_id, metadata["version"])
                    ok, reason = await self._check_completion(player, metadata["completion_check"])
                    if not ok:
                        result.status = "FAILED"
                        result.failure_reason = reason
                        result.details["completion_check"] = "failed"
                        logger.error(
                            "🛑 Workflow %s v%s completion check failed [FAILED]: %s",
                            workflow_id,
                            metadata["version"],
                            reason,
                        )
                if not result.success:
                    await player.capture_interruption(result.status, result.failure_reason)
            except asyncio.CancelledError:
                cancelled_result = RunResult(
                    status="CANCELLED",
                    total_steps=len(macro.get("actions", [])),
                    failure_reason="运行被取消或中断",
                    journal_path=str(run_dir / "journal.jsonl"),
                )
                player.journal.append(
                    "interruption",
                    status="CANCELLED",
                    reason=cancelled_result.failure_reason,
                )
                _persist_terminal(cancelled_result)
                logger.error(
                    "🛑 Workflow %s v%s run interrupted [CANCELLED] (run_id=%s): %s",
                    workflow_id,
                    metadata["version"],
                    run_id,
                    cancelled_result.failure_reason,
                )
                raise
            except Exception as exc:
                error_reason = f"{type(exc).__name__}: {exc}"
                captured = None
                try:
                    captured = await player.capture_interruption("FAILED", error_reason)
                except Exception:
                    captured = None
                if captured is None:
                    player.journal.append("interruption", status="FAILED", reason=error_reason)
                aborted_result = RunResult(
                    status="FAILED",
                    total_steps=len(macro.get("actions", [])),
                    failure_reason=error_reason,
                    journal_path=str(run_dir / "journal.jsonl"),
                    details={"error_type": type(exc).__name__},
                )
                _persist_terminal(aborted_result)
                logger.error(
                    "🛑 Workflow %s v%s run interrupted [FAILED] (run_id=%s): %s",
                    workflow_id,
                    metadata["version"],
                    run_id,
                    error_reason,
                )
                raise
            finally:
                if driver_box is not None and player.driver is not None:
                    driver_box["driver"] = player.driver
            if player.last_divergence is not None:
                journal_events = self._read_journal(Path(run_dir / "journal.jsonl"))
                recovery_actions = [
                    event for event in journal_events if event.get("event") == "recovery_action"
                ]
                candidate_actions = self._candidate_repair_actions(recovery_actions)
                self._write_json(
                    run_dir / "repair_proposal.json",
                    {
                        "status": "pending_review",
                        "workflow_id": workflow_id,
                        "workflow_version": metadata["version"],
                        "failed_step_index": player.last_divergence.get("step_index"),
                        "divergence": player.last_divergence,
                        "recovery_actions": recovery_actions,
                        "candidate_actions": candidate_actions,
                        "run_result": result.as_dict(),
                        "journal": str(run_dir / "journal.jsonl"),
                        "auto_publish": False,
                        "review_note": (
                            "Candidate actions were inferred from a bounded recovery trace. "
                            "Review pre_state, side effects, and repeatability before importing."
                        ),
                    },
                )
            if result.status == "RECOVERED_AND_RESUMED" and player.last_divergence is None:
                self._write_json(
                    run_dir / "repair_proposal.json",
                    {
                        "status": "pending_review",
                        "workflow_id": workflow_id,
                        "workflow_version": metadata["version"],
                        "divergence": player.last_divergence,
                        "run_result": result.as_dict(),
                        "journal": str(run_dir / "journal.jsonl"),
                        "auto_publish": False,
                    },
                )
            _persist_terminal(result)
            try:
                generate_report(run_dir, run_dir / "report.html")
            except Exception as exc:
                result.details["report_error"] = str(exc)
                self._write_json(run_dir / "result.json", result.as_dict())
            if not result.success:
                logger.error(
                    "🛑 Workflow %s v%s stopped/interrupted [%s] (%s/%s steps, run_id=%s): %s",
                    workflow_id,
                    metadata["version"],
                    result.status,
                    result.steps_completed,
                    result.total_steps,
                    run_id,
                    result.failure_reason or "unknown reason",
                )
            return result

    @staticmethod
    def _read_journal(path: Path) -> list[Dict[str, Any]]:
        events = []
        if not path.exists():
            return events
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                events.append(value)
        return events

    @staticmethod
    def _candidate_repair_actions(events: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
        candidates = []
        for event in events:
            if not event.get("success"):
                continue
            action = event.get("action") or {}
            kind = action.get("action_type", action.get("action"))
            if kind == "back":
                candidates.append({"action_type": "back", "source": event})
            elif kind == "wait":
                candidates.append(
                    {
                        "action_type": "wait",
                        "duration": action.get("duration", action.get("seconds", 0.5)),
                        "source": event,
                    }
                )
            elif kind in {"tap", "tap_selector"} and isinstance(action.get("selector"), dict):
                candidates.append(
                    {
                        "action_type": "tap_selector",
                        "selector": action["selector"],
                        "source": event,
                    }
                )
        return candidates

    def report(
        self,
        workflow_id: str,
        *,
        run_id: Optional[str] = None,
        output: Optional[str | Path] = None,
    ) -> Path:
        """Generate an HTML timeline for a stored workflow run."""
        workflow_dir = self._workflow_dir(workflow_id)
        runs_dir = workflow_dir / "runs"
        if run_id is None:
            candidates = list_run_dirs(runs_dir, evidence="manifest.json")
            if not candidates:
                raise FileNotFoundError(f"workflow {workflow_id!r} has no runs")
            run_dir = candidates[-1]
        else:
            run_dir = find_run_dir(runs_dir, run_id)
        if run_dir is None:
            raise FileNotFoundError(f"run {run_id!r} was not found")
        output_path = Path(output) if output else run_dir / "report.html"
        return generate_report(run_dir, output_path)

    @staticmethod
    async def _check_completion(player: MacroPlayer, check: Dict[str, Any]) -> tuple[bool, str]:
        check_type = check.get("type")
        last_reason = "completion check did not match"
        for _ in range(20):
            state = await player.get_current_state_snapshot()
            if check_type == "ui_selector_exists":
                selector = check.get("selector") or {}
                matches = [
                    node
                    for node in state.get("nodes", [])
                    if all(node.get(key) == value for key, value in selector.items())
                ]
                if len(matches) == 1:
                    return True, ""
                last_reason = f"completion selector matched {len(matches)} nodes"
            elif check_type == "package":
                expected = check.get("package")
                observed = (state.get("phone_state") or {}).get("package")
                if observed == expected:
                    return True, ""
                last_reason = f"completion package expected {expected!r}, observed {observed!r}"
            else:
                return False, f"unsupported completion check: {check_type!r}"
            await asyncio.sleep(0.5)
        return False, last_reason

    @staticmethod
    def render_actions(
        actions: list[Dict[str, Any]], params: Dict[str, Any]
    ) -> list[Dict[str, Any]]:
        """Safely substitute ``{{parameter}}`` placeholders without evaluating code."""

        def render(value: Any) -> Any:
            if isinstance(value, dict):
                return {key: render(item) for key, item in value.items()}
            if isinstance(value, list):
                return [render(item) for item in value]
            if not isinstance(value, str):
                return value
            result = value
            for key, replacement in params.items():
                result = result.replace("{{" + key + "}}", str(replacement))
            return result

        return [render(action) for action in actions]

    @staticmethod
    def _resolve_params(schema: Dict[str, Any], supplied: Dict[str, Any]) -> Dict[str, Any]:
        resolved = dict(supplied)
        for name, spec in schema.items():
            if isinstance(spec, dict):
                required = bool(spec.get("required", False))
                if name not in resolved and "default" in spec:
                    resolved[name] = spec["default"]
            else:
                required = False
            if required and name not in resolved:
                raise ValueError(f"missing required workflow parameter: {name}")
        unknown = set(resolved) - set(schema)
        if unknown and schema:
            raise ValueError("unknown workflow parameters: " + ", ".join(sorted(unknown)))
        return resolved

    def runs(self, workflow_id: str) -> list[Dict[str, Any]]:
        runs_dir = self._workflow_dir(workflow_id) / "runs"
        results = []
        for run_dir in list_run_dirs(runs_dir, evidence="result.json"):
            try:
                results.append(self._read_json(run_dir / "result.json"))
            except json.JSONDecodeError:
                continue
        return results

    def _version_dir(self, workflow_id: str, version: Optional[int]) -> Path:
        workflow_dir = self._workflow_dir(workflow_id)
        if version is None:
            active_path = workflow_dir / "active.json"
            if active_path.exists():
                version = int(self._read_json(active_path)["version"])
            else:
                versions = sorted((workflow_dir / "versions").glob("[0-9]*/"))
                if not versions:
                    raise FileNotFoundError(f"workflow {workflow_id!r} has no versions")
                version = int(versions[-1].name)
        version_dir = workflow_dir / "versions" / f"{int(version):04d}"
        if not version_dir.exists():
            raise FileNotFoundError(f"workflow {workflow_id!r} version {version} not found")
        return version_dir

    @staticmethod
    def _next_version(workflow_dir: Path) -> int:
        versions_dir = workflow_dir / "versions"
        if not versions_dir.exists():
            return 1
        versions = [int(path.name) for path in versions_dir.iterdir() if path.name.isdigit()]
        return max(versions, default=0) + 1

    @staticmethod
    def _read_json(path: Path) -> Dict[str, Any]:
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def _write_json(path: Path, value: Dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
                stream.close()
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)

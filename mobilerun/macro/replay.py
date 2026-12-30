"""
Macro Replay Module - Replay recorded UI automation sequences.

This module provides functionality to load and replay macro JSON files
that were generated during MobileAgent trajectory recording.
"""

import asyncio
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, Optional

from mobilerun_core_local.driver.android import AndroidDriver

from mobilerun.agent.utils.trajectory import Trajectory
from mobilerun.macro.action_spec import ActionSet, action_name, is_high_risk_action
from mobilerun.macro.actions import BUILTIN_ACTIONS
from mobilerun.macro.assertions import evaluate_scoped_assertion
from mobilerun.macro.branches import BRANCH_ACTION, BranchChoice, compile_branches, evaluate_branch
from mobilerun.macro.contracts import RecoveryOutcome, RunResult
from mobilerun.macro.handoff import run_agent_handoff
from mobilerun.macro.journal import RunJournal
from mobilerun.macro.matcher import StateMatchResult, compare_states
from mobilerun.macro.recovery_agent import ScopedRecoveryAgent
from mobilerun.macro.recovery_context import RecoveryMemory, redact, redact_screenshot, step_context
from mobilerun.macro.state import (
    MACRO_SCHEMA_VERSION,
    UNSUPPORTED_SCHEMA_MESSAGE,
    normalize_ui_state,
    recovery_page_markers,
    usable_tap_target,
)
from mobilerun.macro.tap_readiness import wait_for_tap_target
from mobilerun.tools.filters import DetailedFilter
from mobilerun.tools.formatters import IndexedFormatter
from mobilerun.tools.ui.provider import AndroidStateProvider

logger = logging.getLogger(__name__)


async def replay_driver_healthy(driver: Any, timeout: float = 2.0) -> bool:
    """Cheap liveness probe for a driver being reused across workflow runs."""
    if driver is None or not getattr(driver, "_connected", False):
        return False
    portal = getattr(driver, "portal", None)
    if portal is None:
        return False
    try:
        result = await asyncio.wait_for(portal.ping(), timeout=timeout)
    except Exception:
        return False
    return isinstance(result, dict) and result.get("status") == "success"


def summarize_observed_state(state: Optional[Dict[str, Any]], limit: int = 12) -> Dict[str, Any]:
    """Compact, redacted screen digest for logs/journals when no screenshot is taken."""
    if not isinstance(state, dict):
        return {}
    safe = redact(state)
    phone = safe.get("phone_state") or {}
    texts: list[str] = []
    nodes = safe.get("nodes") or []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        raw = node.get("text") or node.get("content_description") or ""
        text = " ".join(str(raw).split())
        if not text or text.startswith("android.") or text == node.get("resource_id"):
            continue
        if text.startswith("com.") and ":" in text:
            continue
        if text not in texts:
            texts.append(text[:40])
        if len(texts) >= limit:
            break
    return {
        "package": phone.get("package"),
        "activity": phone.get("activity"),
        "node_count": len(nodes),
        "texts": texts,
    }


class MacroPlayer:
    """
    A class for loading and replaying Mobilerun macro sequences.

    This player can execute recorded UI actions (taps, swipes, text input, key presses)
    on Android devices using AndroidDriver.
    """

    def __init__(
        self,
        device_serial: str = None,
        delay_between_actions: float = 1.0,
        on_mismatch: str = "stop",
        state_timeout: float = 5.0,
        state_threshold: float = 0.85,
        state_poll_interval: float = 0.5,
        handoff_runner=None,
        recovery_runner=None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        config_path: Optional[str] = None,
        journal_path: Optional[str] = None,
        artifacts_dir: Optional[str] = None,
        max_recoveries: int = 1,
        max_recovery_actions: int = 20,
        max_recovery_seconds: float = 300.0,
        app_package: Optional[str] = None,
        recovery_memory_path: Optional[str] = None,
        workflow_context: Optional[Dict[str, Any]] = None,
        action_set: ActionSet | None = None,
        driver: AndroidDriver | None = None,
        capture_step_screenshots: bool = True,
    ):
        """
        Initialize the MacroPlayer.

        Args:
            device_serial: Serial number of the target device. If None, uses ANDROID_SERIAL or the only connected device.
            delay_between_actions: Delay in seconds between each action (default: 1.0s)
            driver: Optional already-connected driver to reuse (e.g. across brokers in one scheduler stage).
            capture_step_screenshots: When False, ordinary pre/post observations only persist
                the state snapshot and an observed-summary log; screenshots are kept for
                evidence_role post observations and for failure/divergence diagnostics.
        """
        self.device_serial = device_serial
        self.delay_between_actions = delay_between_actions
        self.on_mismatch = on_mismatch
        self.state_timeout = state_timeout
        self.state_threshold = state_threshold
        self.state_poll_interval = state_poll_interval
        self.handoff_runner = handoff_runner or run_agent_handoff
        self.action_specs = dict(action_set.actions if action_set is not None else BUILTIN_ACTIONS)
        self.recovery_rules = action_set.recovery_rules if action_set is not None else ()
        self.tap_readiness = action_set.tap_readiness if action_set is not None else ()
        self.recovery_runner = recovery_runner
        if self.recovery_runner is None and on_mismatch == "recover":
            self.recovery_runner = ScopedRecoveryAgent(self)
        self.provider = provider
        self.model = model
        self.config_path = config_path
        self.max_recoveries = max(0, max_recoveries)
        self.max_recovery_actions = max(0, max_recovery_actions)
        self.max_recovery_seconds = max(0.0, max_recovery_seconds)
        self.app_package = app_package
        self.workflow_context = workflow_context or {}
        self.recovery_memory = RecoveryMemory(recovery_memory_path)
        self._recovery_progress = {}
        self.journal = RunJournal(journal_path)
        self.artifacts_dir = Path(artifacts_dir) if artifacts_dir else None
        if self.artifacts_dir:
            (self.artifacts_dir / "states").mkdir(parents=True, exist_ok=True)
            (self.artifacts_dir / "screenshots").mkdir(parents=True, exist_ok=True)
        self.last_divergence: Optional[Dict[str, Any]] = None
        self._last_tap_readiness_reason = ""
        self.state_provider = None
        self._auto_state_provider = False
        self.driver: AndroidDriver | None = driver
        self.capture_step_screenshots = bool(capture_step_screenshots)
        self.manual_review_reason: str | None = None
        self.action_error: str | None = None
        self.credential_manager = None
        self._credential_load_error: Optional[str] = None

    async def _initialize_driver(self) -> AndroidDriver:
        """Initialize AndroidDriver for the target device (or reuse an injected one)."""
        if self.driver is not None:
            ensure = getattr(self.driver, "ensure_connected", None)
            if ensure is not None:
                await ensure()
            return self.driver
        # Guarded taps read the live Portal tree repeatedly during startup.
        # Prefer the TCP observation path for runs that use these guards.
        use_tcp = bool(self.tap_readiness)
        driver = AndroidDriver(serial=self.device_serial, use_tcp=use_tcp)
        await driver.connect()
        # Real devices fall asleep after a short idle (screen_off_timeout
        # is commonly 30min), which drops the adb transport and hangs the
        # first action on a dead shell. Wake the screen if it is off and
        # pin stay-awake so a run never stalls on a sleeping device.
        await self._wake_device_if_asleep(driver=driver)
        if getattr(driver, "portal", None) is None:
            # The Portal HTTP server may not be listening yet (e.g. the
            # accessibility service was just (re)enabled or the app was
            # killed). Launch the app, give it a moment, then reconnect;
            # without Portal, state falls back to flaky uiautomator dumps.
            try:
                device = getattr(driver, "device", None)
                if device is not None:
                    await device.shell("monkey -p com.mobilerun.portal 1")
                    await asyncio.sleep(5.0)
            except Exception:
                logger.debug("Portal app launch attempt failed", exc_info=True)
            retry_driver = AndroidDriver(serial=self.device_serial, use_tcp=use_tcp)
            try:
                await retry_driver.connect()
                if getattr(retry_driver, "portal", None) is not None:
                    driver = retry_driver
            except Exception:
                logger.debug("Portal retry connect failed", exc_info=True)
        self.driver = driver
        if self.app_package and getattr(self.driver, "device", None) is not None:
            await self.driver.device.shell(f"monkey -p {self.app_package} 1")
            await asyncio.sleep(1.0)
        if self.driver.portal is not None:
            logger.info(
                f"🤖 Initialized driver for device: {self.device_serial} (Portal)"
            )
        else:
            logger.warning(
                f"🤖 Initialized driver for device: {self.device_serial} "
                "(ADB-only; Portal unavailable)"
            )
        return self.driver

    async def _wake_device_if_asleep(self, driver=None) -> None:
        """Wake the device only when its screen is off, then pin stay-awake."""
        driver = driver if driver is not None else self.driver
        device = getattr(driver, "device", None)
        if device is None:
            return
        try:
            awake = False
            power_dump = ""
            try:
                power_dump = await device.shell("dumpsys power")
                awake = (
                    "mWakefulness=Awake" in power_dump
                    or "mWakefulness=1" in power_dump
                    or "Display Power: state=ON" in power_dump
                )
            except Exception:
                # State unreadable: treat as asleep; WAKEUP is a no-op when awake.
                logger.debug("Could not read device power state", exc_info=True)
            if not awake:
                logger.info(f"😴 Device {self.device_serial} screen is off; waking it up")
                await device.shell("input keyevent KEYCODE_WAKEUP")
            # Pin stay-awake for the rest of the run (effective while on USB power).
            # `svc` boots a JVM (~0.9s); skip it when AC|USB|wireless (7, what it sets) are already on.
            setting = re.search(r"mStayOnWhilePluggedInSetting=(\d+)", power_dump)
            if not setting or int(setting.group(1)) & 7 != 7:
                await device.shell("svc power stayon true")
        except Exception:
            logger.debug("Screen wake/stay-awake failed", exc_info=True)

    def load_macro_from_file(self, macro_file_path: str) -> Dict[str, Any]:
        """
        Load macro data from a JSON file.

        Args:
            macro_file_path: Path to the macro JSON file

        Returns:
            Dictionary containing the macro data
        """
        return Trajectory.load_macro_sequence(macro_file_path)

    def load_macro_from_folder(self, trajectory_folder: str) -> Dict[str, Any]:
        """
        Load macro data from a trajectory folder.

        Args:
            trajectory_folder: Path to the trajectory folder containing macro.json

        Returns:
            Dictionary containing the macro data
        """
        return Trajectory.load_macro_sequence(trajectory_folder)

    def _load_credential_manager(self):
        if self.credential_manager is not None:
            return self.credential_manager

        from mobilerun.config_manager.loader import ConfigLoader
        from mobilerun.credential_manager import FileCredentialManager

        config_path = self.config_path
        if config_path is None:
            default_config_path = ConfigLoader.get_default_config_path()
            if not default_config_path.exists():
                self._credential_load_error = "no Mobilerun config file was found"
                return None
            config_path = str(default_config_path)

        try:
            config = ConfigLoader.load(config_path)
            credential_manager = FileCredentialManager(config.credentials)
        except Exception as e:
            self._credential_load_error = str(e)
            logger.debug("Failed to load credentials for macro replay: %s", e)
            return None

        if not credential_manager.secrets:
            self._credential_load_error = "credentials are disabled or empty"
            return None

        self.credential_manager = credential_manager
        self._credential_load_error = None
        return self.credential_manager

    async def get_current_state_snapshot(self) -> Dict[str, Any]:
        driver = await self._initialize_driver()
        if self.state_provider is None and isinstance(driver, AndroidDriver):
            self.state_provider = AndroidStateProvider(
                driver,
                tree_filter=DetailedFilter(),
                tree_formatter=IndexedFormatter(),
                use_normalized=False,
            )
            self._auto_state_provider = True
        if self.state_provider is not None:
            try:
                return normalize_ui_state(await self.state_provider.get_state())
            except Exception as e:
                logger.debug("Falling back to raw driver state: %s", e)
        try:
            raw_state = await driver.get_ui_tree()
            return normalize_ui_state(raw_state)
        except Exception as e:
            logger.debug("Falling back to file-based UI dump: %s", e)
            return normalize_ui_state(await self._get_file_based_ui_state(driver))

    async def _get_file_based_ui_state(self, driver: AndroidDriver) -> Dict[str, Any]:
        """Read an Android UI dump through a file when /dev/tty is unavailable."""
        device = getattr(driver, "device", None)
        if device is None:
            raise RuntimeError("Android driver does not expose an ADB device")
        path = "/sdcard/mobilerun_macro_window.xml"
        # A failed dump leaves the previous dump in place; reading it would
        # return a stale screen state (e.g. the launcher from an earlier run).
        await device.shell(f"rm -f {path}")
        await device.shell(f"uiautomator dump {path}")
        raw_xml = await device.shell(f"cat {path}")
        start = raw_xml.find("<?xml")
        end = raw_xml.find("</hierarchy>", start)
        if start < 0 or end < 0:
            raise ValueError("file-based UI dump did not contain XML")
        root = ET.fromstring(raw_xml[start : end + len("</hierarchy>")])

        def convert(element):
            attrs = element.attrib
            node = {
                "resourceId": attrs.get("resource-id", ""),
                "className": attrs.get("class", ""),
                "text": attrs.get("text", ""),
                "contentDescription": attrs.get("content-desc", ""),
                "clickable": attrs.get("clickable", "false"),
                "enabled": attrs.get("enabled", "true"),
                "focused": attrs.get("focused", "false"),
                "bounds": attrs.get("bounds", ""),
                "children": [convert(child) for child in element],
            }
            return node

        children = [convert(child) for child in root]
        package = next(
            (node.attrib.get("package") for node in root.iter() if node.attrib.get("package")),
            None,
        )
        return {
            "a11y_tree": children,
            "phone_state": {"packageName": package},
        }

    async def wait_for_pre_state(
        self, pre_state: Optional[Dict[str, Any]], step_number: int, *, action=None
    ) -> tuple[bool, Optional[Dict[str, Any]], Optional[StateMatchResult]]:
        if not pre_state:
            return True, None, None

        deadline = time.monotonic() + self.state_timeout
        last_state = None
        last_result = None
        wait_logged_at: Optional[float] = None

        while True:
            try:
                current_state = await self.get_current_state_snapshot()
            except Exception as exc:
                # Transient state-observation failures (busy UI, failed dump)
                # must keep polling until the deadline instead of crashing.
                logger.warning(
                    "State snapshot failed before step %s, retrying: %s",
                    step_number,
                    exc,
                )
                current_state = None
                last_result = None
                if time.monotonic() >= deadline:
                    logger.error(
                        "State snapshot timed out before step %s after %.0fs",
                        step_number,
                        self.state_timeout,
                    )
                    return False, None, None
                await asyncio.sleep(self.state_poll_interval)
                continue
            result = compare_states(pre_state, current_state, self.state_threshold)
            if result.matches and action:
                reason = self._action_readiness_error(action, current_state)
                if reason:
                    result = StateMatchResult(False, result.score, reason)
            if result.matches:
                return True, current_state, result

            last_state = current_state
            last_result = result
            now = time.monotonic()
            if now >= deadline:
                logger.error(
                    "State mismatch before step %s: %s", step_number, result.reason
                )
                return False, last_state, last_result
            if wait_logged_at is None:
                logger.info(
                    "⏳ Waiting for step %s pre-state (timeout %.0fs): %s",
                    step_number,
                    self.state_timeout,
                    result.reason,
                )
                wait_logged_at = now
            elif now - wait_logged_at >= 10.0:
                logger.info(
                    "⏳ Still waiting for step %s pre-state (%.0fs left): %s",
                    step_number,
                    max(0.0, deadline - now),
                    result.reason,
                )
                wait_logged_at = now

            await asyncio.sleep(self.state_poll_interval)

    def _action_readiness_error(self, action, state):
        spec = self.action_specs.get(action_name(action))
        return spec.readiness_error(action, state) if spec and spec.readiness_error else None

    def _describe_action(self, action: Dict[str, Any]) -> str:
        """Short console-friendly description that never reveals secret values."""
        action_type = action.get("action_type", action.get("type", "unknown"))
        if action_type == "tap_selector":
            selector = action.get("selector") or {}
            detail = str(selector.get("text") or selector.get("resource_id") or "")
        elif action_type == "type_secret":
            detail = str(action.get("secret_id") or "")
        elif action_type == "wait":
            detail = f"{action.get('duration', 1.0)}s"
        elif action_type == "verify_nodes_text_equal":
            detail = str(action.get("label") or action.get("phase") or "")
        else:
            spec = self.action_specs.get(action_name(action))
            detail = spec.describe(action) if spec and spec.describe else ""
        return f"{action_type} {detail}".strip()

    @staticmethod
    def _journal_action(action: Dict[str, Any]) -> Dict[str, Any]:
        """Return a useful action summary without persisting secret values."""
        summary = {}
        for key, value in action.items():
            if key in {"text", "value", "secret", "secret_value"} and action.get(
                "action_type", action.get("type")
            ) == "type_secret":
                summary[key] = "<REDACTED>"
            else:
                summary[key] = value
        return summary

    def _write_snapshot(self, step_index: int, phase: str, state: Dict[str, Any]) -> Optional[str]:
        if self.artifacts_dir is None:
            return None
        path = self.artifacts_dir / "states" / f"step-{step_index + 1:04d}-{phase}.json"
        try:
            path.write_text(
                json.dumps(redact(state), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        except OSError as exc:
            logger.debug("Could not write %s state snapshot: %s", phase, exc)
            return None
        return str(path.relative_to(self.artifacts_dir.parent))

    async def _capture_artifacts(
        self,
        step_index: int,
        phase: str,
        state: Optional[Dict[str, Any]],
        *,
        capture_screenshot: bool = True,
    ) -> Dict[str, str]:
        """Persist a state and (optionally) screenshot without making artifact failure fatal."""
        artifacts: Dict[str, str] = {}
        if state is not None:
            snapshot_path = self._write_snapshot(step_index, phase, state)
            if snapshot_path:
                artifacts["state_path"] = snapshot_path
        if self.artifacts_dir is None or not capture_screenshot:
            return artifacts
        try:
            driver = await self._initialize_driver()
            screenshot = redact_screenshot(await driver.screenshot(), state)
            screenshot_path = (
                self.artifacts_dir / "screenshots" / f"step-{step_index + 1:04d}-{phase}.png"
            )
            screenshot_path.write_bytes(screenshot)
            artifacts["screenshot_path"] = str(
                screenshot_path.relative_to(self.artifacts_dir.parent)
            )
        except Exception as exc:
            artifacts["screenshot_error"] = str(exc)
            logger.debug("Could not capture %s artifact for step %s: %s", phase, step_index + 1, exc)
        return artifacts

    def _should_capture_step_screenshot(self, action: Dict[str, Any], phase: str) -> bool:
        if self.capture_step_screenshots:
            return True
        # Evidence screenshots stay on (audit report embeds them); everything else
        # is recorded as state snapshot + observed-summary log instead.
        return phase == "post" and bool(action.get("evidence_role"))

    def _log_observation(
        self,
        step_number: int,
        total_steps: int,
        phase: str,
        summary: Dict[str, Any],
        artifacts: Dict[str, str],
        captured_screenshot: bool,
    ) -> None:
        texts = summary.get("texts") or []
        state_path = artifacts.get("state_path")
        logger.info(
            "👁️ Step %s/%s %s观测%s：pkg=%s activity=%s nodes=%s 文本=%s%s",
            step_number,
            total_steps,
            "前置" if phase == "pre" else "后置",
            "" if captured_screenshot else "（未截图，仅记录快照摘要）",
            summary.get("package") or "—",
            summary.get("activity") or "—",
            summary.get("node_count", 0),
            "、".join(texts[:8]) or "—",
            f" 快照={state_path}" if state_path else "",
        )

    async def capture_interruption(self, status: str, reason: str | None = None) -> Optional[str]:
        """Capture the device screen when a run stops before normal completion."""
        if self.artifacts_dir is None:
            return None
        screenshot_path = self.artifacts_dir / "screenshots" / "interrupted.png"
        try:
            driver = await self._initialize_driver()
            screenshot_path.write_bytes(await driver.screenshot())
        except Exception as exc:
            logger.debug("Could not capture interruption screenshot: %s", exc)
            return None
        relative_path = str(screenshot_path.relative_to(self.artifacts_dir.parent))
        self.journal.append(
            "interruption",
            status=status,
            reason=reason,
            screenshot_path=relative_path,
        )
        logger.info("📸 Captured interruption screenshot: %s", relative_path)
        return relative_path

    def _tap_readiness_for(self, action):
        if action_name(action) != "tap_selector":
            return None
        selector = action.get("selector")
        if not isinstance(selector, dict) or not selector:
            return None
        for rule in self.tap_readiness:
            if rule.selector == selector:
                return rule
            # A model-supplied selector may be less specific than the recorded
            # one (e.g. text only); if it targets the guarded control it must
            # still pass the same readiness guard.
            if rule.selector and all(
                rule.selector.get(key) == value for key, value in selector.items()
            ):
                return rule
        return None

    async def replay_action(
        self, action: Dict[str, Any], current_state: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Dispatch one action from this run's action set."""
        kind = action_name(action)
        spec = self.action_specs.get(kind)
        if spec is None:
            logger.warning("⚠️  Unknown or disabled action type: %s", kind)
            return False
        driver = await self._initialize_driver()
        self._last_tap_readiness_reason = ""
        try:
            if policy := self._tap_readiness_for(action):
                logger.info("Waiting for selector %s to be ready", policy.selector)
                point, reason = await wait_for_tap_target(driver, action, policy, self.state_threshold)
                if point is None:
                    self._last_tap_readiness_reason = reason
                    logger.warning("Guarded tap target not ready: %s", reason)
                    self.journal.append("tap_readiness_blocked", selector=policy.selector, reason=reason)
                    return False
                logger.info("Guarded tap target ready; tapping (%s, %s)", *point)
                return await driver.tap(*point) is not False
            return await spec.handler(self, driver, action, current_state)
        except Exception as e:
            logger.error("❌ Error executing action %s: %s", kind, e)
            return False

    async def replay_macro_result(
        self,
        macro_data: Dict[str, Any],
        start_from_step: int = 0,
        max_steps: Optional[int] = None,
    ) -> RunResult:
        """Replay a macro and return an auditable structured result."""
        if not macro_data or "actions" not in macro_data:
            logger.error("❌ Invalid macro data - no actions found")
            return RunResult(status="FAILED", failure_reason="no actions found")
        if macro_data.get("macro_schema_version") != MACRO_SCHEMA_VERSION:
            raise ValueError(UNSUPPORTED_SCHEMA_MESSAGE)

        all_actions = macro_data["actions"]
        self._workflow_steps = [step_context(index, action) for index, action in enumerate(all_actions)]
        description = macro_data.get("goal") or macro_data.get("description", "Unknown macro")
        total_actions = len(all_actions)
        actions = all_actions[start_from_step:]
        if max_steps is not None:
            actions = actions[:max_steps]

        result = RunResult(
            status="MACRO_SUCCESS",
            total_steps=len(actions),
            last_verified_checkpoint=start_from_step - 1,
            journal_path=str(self.journal.path) if self.journal.path else None,
        )
        end_index = start_from_step + len(actions)
        try:
            plan = compile_branches(all_actions)
            plan.validate_range(start_from_step, end_index)
        except ValueError as exc:
            return self._failed_result(result, 0, str(exc), status="BLOCKED")
        if plan.branches:
            if self.on_mismatch == "agent":
                return self._failed_result(result, 0, "branched workflows require stop or scoped recovery", status="BLOCKED")
            result.details["steps_skipped"] = 0
        for action in actions:
            kind = action_name(action)
            if kind != BRANCH_ACTION and kind not in self.action_specs:
                return self._failed_result(result, 0, f"unknown or disabled action type: {kind!r}")

        logger.info(f"🎬 Starting macro replay: '{description}'")
        logger.info(f"📊 Total actions to execute: {len(actions)} / {total_actions}")

        try:
            return await self._replay_macro_steps(
                all_actions=all_actions,
                actions=actions,
                plan=plan,
                result=result,
                description=description,
                start_from_step=start_from_step,
                end_index=end_index,
            )
        except asyncio.CancelledError:
            logger.error(
                "🛑 Macro replay interrupted [CANCELLED] (%s/%s steps completed)",
                result.steps_completed,
                result.total_steps,
            )
            raise
        except Exception as exc:
            logger.error(
                "🛑 Macro replay interrupted [ERROR] (%s/%s steps completed): %s: %s",
                result.steps_completed,
                result.total_steps,
                type(exc).__name__,
                exc,
            )
            raise

    async def _replay_macro_steps(
        self,
        *,
        all_actions: list[Dict[str, Any]],
        actions: list[Dict[str, Any]],
        plan,
        result: RunResult,
        description: str,
        start_from_step: int,
        end_index: int,
    ) -> RunResult:
        recovered = False
        side_effect_executed = False

        next_index = start_from_step
        for position, action in enumerate(actions):
            step_index = start_from_step + position
            step_number = step_index + 1
            action_type = action.get("action_type", action.get("type", "unknown"))
            if step_index < next_index:
                result.details["steps_skipped"] += 1
                self.journal.append(
                    "step", index=step_index, step=step_number, status="SKIPPED",
                    action_type=action_type, action=self._journal_action(action),
                )
                logger.info(
                    "⏭️ Step %s/%s skipped (%s)",
                    step_number,
                    result.total_steps,
                    action_type,
                )
                continue
            offset = result.steps_completed
            next_index = plan.successor(step_index)
            completed_by_recovery = False
            verified_recoveries = []
            next_action = all_actions[next_index] if next_index < len(all_actions) else None
            self.journal.append(
                "step",
                index=step_index,
                step=step_number,
                status="PENDING",
                action_type=action_type,
                action=self._journal_action(action),
            )
            logger.info(
                "▶️ Step %s/%s · %s",
                step_number,
                result.total_steps,
                self._describe_action(action),
            )

            if branch := plan.branches.get(step_index):
                self.journal.append(
                    "step", index=step_index, step=step_number, status="STARTED",
                    action_type=action_type, action=self._journal_action(action),
                )
                choice, reason = await self._observe_branch(action, step_index)
                if choice is None:
                    status = "UNKNOWN_OUTCOME" if side_effect_executed else "BLOCKED"
                    result.details.update(manual_review_required=True, failure_code="BRANCH_UNDETERMINED")
                    self.journal.append(
                        "step", index=step_index, step=step_number, status=status,
                        action_type=action_type, reason=reason, failure_code="BRANCH_UNDETERMINED",
                    )
                    return self._failed_result(result, offset, reason, status=status)
                next_index = branch.target(choice)
                result.steps_completed += 1
                result.last_verified_checkpoint = step_index
                self.journal.append(
                    "step", index=step_index, step=step_number, status="VERIFIED",
                    action_type=action_type, action=self._journal_action(action),
                )
                logger.info(
                    "🔀 Step %s/%s branch -> %s (%s)",
                    step_number,
                    result.total_steps,
                    choice,
                    reason,
                )
                continue

            remaining_actions = (
                [all_actions[index] for index in plan.recovery_indices(step_index, end_index)]
                if plan.branches else all_actions[step_index:]
            )
            guarded_tap = self._tap_readiness_for(action) is not None
            self.manual_review_reason = None
            self.action_error = None
            while True:
                # Entry actions are responsible for establishing their own app
                # context; requiring the recorder's launcher snapshot here makes
                # replay depend on launcher layout, date widgets, and icons.
                spec = self.action_specs.get(action_name(action))
                if guarded_tap or (spec is not None and spec.establishes_context):
                    # Guarded taps check their preconditions on the same fresh
                    # Portal tree used to establish clickability. Start/wait
                    # actions establish context or settle the page themselves.
                    current_state, match_result = None, None
                    state_matched = True
                else:
                    state_matched, current_state, match_result = await self.wait_for_pre_state(
                        action.get("pre_state"), step_number, action=action
                    )
                if state_matched:
                    capture_shot = self._should_capture_step_screenshot(action, "pre")
                    artifacts = await self._capture_artifacts(
                        step_index, "pre", current_state, capture_screenshot=capture_shot
                    )
                    summary = summarize_observed_state(current_state)
                    self._log_observation(
                        step_number,
                        result.total_steps,
                        "pre",
                        summary,
                        artifacts,
                        "screenshot_path" in artifacts,
                    )
                    self.journal.append(
                        "observation",
                        index=step_index,
                        step=step_number,
                        phase="pre",
                        match_score=match_result.score if match_result else None,
                        match_reason=match_result.reason if match_result else None,
                        observed_summary=summary,
                        screenshot_skipped=not capture_shot,
                        **artifacts,
                    )
                    break

                self.last_divergence = {
                    "step": step_number,
                    "step_index": step_index,
                    "action_type": action_type,
                    "phase": "pre",
                    "reason": match_result.reason if match_result else "state mismatch",
                    "score": match_result.score if match_result else None,
                    "expected_pre_state": action.get("pre_state") or {},
                    "observed_state": current_state or {},
                    "last_verified_checkpoint": result.last_verified_checkpoint,
                    "remaining_actions": remaining_actions,
                }
                divergence_artifacts = await self._capture_artifacts(
                    step_index, "divergence", current_state
                )
                self.journal.append(
                    "divergence", **self.last_divergence, **divergence_artifacts
                )
                logger.warning(
                    "⚠️ Step %s/%s diverged: %s",
                    step_number,
                    result.total_steps,
                    self.last_divergence["reason"],
                )

                if action_type == "assert_scoped_field":
                    verdict = evaluate_scoped_assertion(action, current_state)
                    if verdict.failure_code in {"OBSERVATION_UNAVAILABLE", "AMBIGUOUS_TARGET", "VALUE_MISMATCH"}:
                        result.details["failure_code"] = verdict.failure_code
                        status = "UNKNOWN_OUTCOME" if side_effect_executed else "BLOCKED"
                        return self._failed_result(result, offset, verdict.reason, status=status)
                if self._is_high_risk(action):
                    status = "UNKNOWN_OUTCOME" if side_effect_executed else "BLOCKED"
                    return self._failed_result(result, offset, self.last_divergence["reason"], status=status)

                if self.on_mismatch == "agent":
                    logger.warning("🤖 Handing off to agent after macro divergence")
                    fallback = await self.handoff_runner(
                        goal=description,
                        device_serial=self.device_serial,
                        provider=self.provider,
                        model=self.model,
                        config_path=self.config_path,
                        divergence=self.last_divergence,
                        current_state=current_state or {},
                        remaining_actions=all_actions[step_index:],
                    )
                    handoff_result = RunResult(
                        status="FALLBACK_COMPLETED" if fallback else "BLOCKED",
                        total_steps=len(actions),
                        steps_completed=offset,
                        llm_calls=1,
                        recovery_attempts=1,
                        last_verified_checkpoint=result.last_verified_checkpoint,
                        failure_reason=None if fallback else "agent handoff failed",
                        journal_path=result.journal_path,
                    )
                    if fallback:
                        logger.info(
                            "🏁 Macro replay finished [FALLBACK_COMPLETED] (%s/%s macro steps before handoff)",
                            offset,
                            len(actions),
                        )
                    else:
                        logger.error(
                            "🛑 Macro replay interrupted [BLOCKED] (%s/%s steps completed): agent handoff failed",
                            offset,
                            len(actions),
                        )
                    return handoff_result

                if self.on_mismatch != "recover":
                    return self._failed_result(result, offset, self.last_divergence["reason"])
                if result.recovery_attempts >= self.max_recoveries:
                    return self._failed_result(result, offset, "recovery budget exhausted")
                if self.recovery_runner is None:
                    return self._failed_result(
                        result, offset, "no scoped recovery runner configured"
                    )

                outcome = await self._attempt_step_recovery(result, description, action)
                if outcome.agent_actions > self.max_recovery_actions:
                    return self._failed_result(
                        result, offset, "recovery action budget exceeded"
                    )
                if not outcome.recovered:
                    failure_status = (
                        "UNKNOWN_OUTCOME"
                        if outcome.status == "UNKNOWN_OUTCOME"
                        else "BLOCKED"
                    )
                    return self._failed_result(
                        result,
                        offset,
                        outcome.reason or outcome.status,
                        status=failure_status,
                    )
                if outcome.status == "RECOVERED_TO_CHECKPOINT" and (
                    outcome.checkpoint is None or outcome.checkpoint != step_index
                ):
                    return self._failed_result(
                        result,
                        offset,
                        "recovery may only resume at the failed step without an explicit verifier",
                    )
                rejoined, current_state, completed_by_recovery = await self._verify_recovery_rejoin(
                    outcome, action, next_action, step_index
                )
                if not rejoined:
                    return self._failed_result(result, offset, "recovery rejoin verification failed", status="BLOCKED")
                verified_recoveries.append(outcome)
                recovered = True
                if completed_by_recovery:
                    break

            self.journal.append(
                "step",
                index=step_index,
                step=step_number,
                status="STARTED",
                action_type=action_type,
                action=self._journal_action(action),
            )
            self._last_assertion_verdict = None
            success = completed_by_recovery or await self.replay_action(action, current_state=current_state)
            while (
                not success
                and guarded_tap
                and not completed_by_recovery
                and not self._is_high_risk(action)
                and self.on_mismatch == "recover"
                and self.recovery_runner is not None
                and result.recovery_attempts < self.max_recoveries
            ):
                # The guard itself can never be bypassed, but AI recovery may
                # restore the precondition (foreground app, dismissed overlay,
                # page context). Coordinate taps and completion claims are
                # disabled for the guarded step, and the recorded guarded tap is
                # always replayed through the same readiness guard afterwards.
                readiness_reason = getattr(self, "_last_tap_readiness_reason", "")
                failure_reason = "guarded tap target not ready or tap failed"
                if readiness_reason:
                    failure_reason = f"{failure_reason} ({readiness_reason})"
                try:
                    failure_state = await self.get_current_state_snapshot()
                except Exception:
                    failure_state = current_state or {}
                self.last_divergence = {
                    "step": step_number,
                    "step_index": step_index,
                    "action_type": action_type,
                    "phase": "guard",
                    "reason": failure_reason,
                    "score": None,
                    "expected_pre_state": action.get("pre_state") or {},
                    "observed_state": failure_state or {},
                    "last_verified_checkpoint": result.last_verified_checkpoint,
                    "remaining_actions": remaining_actions,
                }
                divergence_artifacts = await self._capture_artifacts(
                    step_index, "divergence", failure_state
                )
                self.journal.append("divergence", **self.last_divergence, **divergence_artifacts)
                logger.warning(
                    "⚠️ Step %s/%s diverged: %s",
                    step_number,
                    result.total_steps,
                    self.last_divergence["reason"],
                )
                outcome = await self._attempt_step_recovery(result, description, action)
                if outcome.agent_actions > self.max_recovery_actions:
                    return self._failed_result(
                        result, offset, "recovery action budget exceeded"
                    )
                if not outcome.recovered:
                    failure_status = (
                        "UNKNOWN_OUTCOME"
                        if outcome.status == "UNKNOWN_OUTCOME"
                        else "BLOCKED"
                    )
                    return self._failed_result(
                        result,
                        offset,
                        outcome.reason or outcome.status,
                        status=failure_status,
                    )
                if outcome.status == "RECOVERED_TO_CHECKPOINT" and (
                    outcome.checkpoint is None or outcome.checkpoint != step_index
                ):
                    return self._failed_result(
                        result,
                        offset,
                        "recovery may only resume at the failed step without an explicit verifier",
                    )
                # A guarded tap can only be completed by replay_action passing
                # its readiness guard, never by a recovery completion claim.
                outcome.metadata["completed_step"] = False
                rejoined, current_state, _ = await self._verify_recovery_rejoin(
                    outcome, action, next_action, step_index, phase="guard"
                )
                if not rejoined:
                    return self._failed_result(
                        result, offset, "recovery rejoin verification failed", status="BLOCKED"
                    )
                verified_recoveries.append(outcome)
                recovered = True
                success = await self.replay_action(action, current_state=current_state)
            if not success and guarded_tap:
                # Guarded tap still not ready after any recovery attempts.
                self.journal.append("step", index=step_index, step=step_number,
                                    status="BLOCKED", action_type=action_type)
                readiness_reason = getattr(self, "_last_tap_readiness_reason", "")
                failure_reason = "guarded tap target not ready or tap failed"
                if readiness_reason:
                    failure_reason = f"{failure_reason} ({readiness_reason})"
                return self._failed_result(result, offset, failure_reason, status="BLOCKED")
            assertion_verdict = getattr(self, "_last_assertion_verdict", None)
            skip_assertion_recovery = (
                assertion_verdict is not None
                and assertion_verdict.failure_code
                in {"VALUE_MISMATCH", "AMBIGUOUS_TARGET", "OBSERVATION_UNAVAILABLE"}
            )
            if (
                not success
                and not self._is_high_risk(action)
                and self.manual_review_reason is None
                and not skip_assertion_recovery
                and self.on_mismatch == "recover"
            ):
                try:
                    failure_state = await self.get_current_state_snapshot()
                except Exception:
                    failure_state = current_state or {}
                self.last_divergence = {
                    "step": step_number,
                    "step_index": step_index,
                    "action_type": action_type,
                    "phase": "action",
                    "reason": self.action_error or f"action failed: {action_type}",
                    "score": None,
                    "expected_pre_state": action.get("pre_state") or {},
                    "observed_state": failure_state or {},
                    "last_verified_checkpoint": result.last_verified_checkpoint,
                    "remaining_actions": remaining_actions,
                }
                divergence_artifacts = await self._capture_artifacts(
                    step_index, "divergence", failure_state
                )
                self.journal.append("divergence", **self.last_divergence, **divergence_artifacts)
                logger.warning(
                    "⚠️ Step %s/%s diverged: %s",
                    step_number,
                    result.total_steps,
                    self.last_divergence["reason"],
                )
                if result.recovery_attempts < self.max_recoveries and self.recovery_runner is not None:
                    outcome = await self._attempt_step_recovery(result, description, action)
                    if outcome.recovered and outcome.agent_actions <= self.max_recovery_actions:
                        if outcome.status == "RECOVERED_TO_CHECKPOINT" and outcome.checkpoint != step_index:
                            return self._failed_result(result, offset, "unverified recovery checkpoint", status="BLOCKED")
                        rejoined, current_state, completed_by_recovery = await self._verify_recovery_rejoin(
                            outcome, action, next_action, step_index, phase="action"
                        )
                        if not rejoined:
                            return self._failed_result(result, offset, "recovery rejoin verification failed", status="BLOCKED")
                        verified_recoveries.append(outcome)
                        recovered = True
                        if action_type == "assert_scoped_field":
                            # Never allow recovery to mark an assertion completed; always re-verify with the original rule.
                            completed_by_recovery = False
                        self._last_assertion_verdict = None
                        success = completed_by_recovery or await self.replay_action(action, current_state=current_state)
                    elif outcome.status == "UNKNOWN_OUTCOME":
                        return self._failed_result(
                            result,
                            offset,
                            outcome.reason or outcome.status,
                            status="UNKNOWN_OUTCOME",
                        )
            if not success:
                status = "UNKNOWN_OUTCOME" if self._is_high_risk(action) or side_effect_executed else "FAILED"
                final_verdict = getattr(self, "_last_assertion_verdict", None)
                failure_reason = self.action_error or f"{status.lower()}: action failed: {action_type}"
                if final_verdict is not None:
                    failure_reason = f"{final_verdict.failure_code}: {final_verdict.reason}"
                    result.details["failure_code"] = final_verdict.failure_code
                if self.manual_review_reason:
                    failure_reason = self.manual_review_reason
                    result.details["manual_review_required"] = True
                    try:
                        failure_state = await self.get_current_state_snapshot()
                    except Exception:
                        failure_state = None
                    evidence = await self._capture_artifacts(step_index, "manual-review", failure_state)
                    self.journal.append(
                        "manual_review_required", index=step_index, reason=failure_reason, **evidence
                    )
                self.journal.append(
                    "step",
                    index=step_index,
                    step=step_number,
                    status=status,
                    action_type=action_type,
                    **(
                        {"failure_code": final_verdict.failure_code}
                        if final_verdict is not None
                        else {}
                    ),
                )
                return self._failed_result(
                    result,
                    offset,
                    failure_reason,
                    status=status,
                )

            if self._is_high_risk(action):
                side_effect_executed = True

            post_state = action.get("post_state")
            capture_post_shot = self._should_capture_step_screenshot(action, "post")
            if post_state:
                verified, observed, post_match = await self.wait_for_pre_state(
                    post_state, step_number
                )
                artifacts = await self._capture_artifacts(
                    step_index, "post", observed, capture_screenshot=capture_post_shot
                )
                summary = summarize_observed_state(observed)
                self._log_observation(
                    step_number,
                    result.total_steps,
                    "post",
                    summary,
                    artifacts,
                    "screenshot_path" in artifacts,
                )
                self.journal.append(
                    "observation",
                    index=step_index,
                    step=step_number,
                    phase="post",
                    match_score=post_match.score if post_match else None,
                    match_reason=post_match.reason if post_match else None,
                    verified=verified,
                    observed_summary=summary,
                    screenshot_skipped=not capture_post_shot,
                    **artifacts,
                )
            else:
                try:
                    observed = await self.get_current_state_snapshot()
                except Exception as exc:
                    observed = None
                    logger.debug(
                        "Could not observe post-state for step %s: %s", step_number, exc
                    )
                artifacts = await self._capture_artifacts(
                    step_index, "post", observed, capture_screenshot=capture_post_shot
                )
                summary = summarize_observed_state(observed)
                self._log_observation(
                    step_number,
                    result.total_steps,
                    "post",
                    summary,
                    artifacts,
                    "screenshot_path" in artifacts,
                )
                self.journal.append(
                    "observation",
                    index=step_index,
                    step=step_number,
                    phase="post",
                    observed_summary=summary,
                    screenshot_skipped=not capture_post_shot,
                    **artifacts,
                )
            if post_state:
                if not verified:
                    if "screenshot_path" not in artifacts:
                        # Keep a diagnostic screenshot when a postcondition fails.
                        artifacts = {
                            **artifacts,
                            **await self._capture_artifacts(step_index, "divergence", observed),
                        }
                    reason = post_match.reason if post_match else "postcondition failed"
                    self.last_divergence = {
                        "step": step_number, "step_index": step_index, "action_type": action_type,
                        "phase": "post", "reason": reason,
                        "score": post_match.score if post_match else None,
                        "expected_pre_state": action.get("pre_state") or {},
                        "expected_post_state": post_state, "observed_state": observed or {},
                        "last_verified_checkpoint": result.last_verified_checkpoint,
                        "remaining_actions": remaining_actions,
                    }
                    self.journal.append("divergence", **self.last_divergence, **artifacts)
                    if (self.on_mismatch == "recover" and not self._is_high_risk(action)
                            and result.recovery_attempts < self.max_recoveries and self.recovery_runner is not None):
                        outcome = await self._attempt_step_recovery(result, description, action)
                        if (outcome.recovered and outcome.agent_actions <= self.max_recovery_actions
                                and (outcome.status != "RECOVERED_TO_CHECKPOINT"
                                     or outcome.checkpoint == step_index)):
                            verified, observed, _ = await self._verify_recovery_rejoin(
                                outcome, action, next_action, step_index, phase="post"
                            )
                            if verified:
                                verified_recoveries.append(outcome)
                                recovered = True
                            else:
                                reason = "recovery rejoin verification failed"
                        else:
                            reason = outcome.reason or outcome.status
                            if outcome.status == "UNKNOWN_OUTCOME":
                                return self._failed_result(result, offset, reason, status="UNKNOWN_OUTCOME")
                if not verified:
                    self.journal.append(
                        "step",
                        index=step_index,
                        step=step_number,
                        status="FAILED",
                        action_type=action_type,
                        action=self._journal_action(action),
                        reason=reason,
                    )
                    return self._failed_result(
                        result,
                        offset,
                        reason,
                        status="UNKNOWN_OUTCOME" if self._is_high_risk(action) or side_effect_executed else "FAILED",
                    )

            result.steps_completed = offset + 1
            result.last_verified_checkpoint = step_index
            self.journal.append(
                "step",
                index=step_index,
                step=step_number,
                status="VERIFIED",
                action_type=action_type,
                action=self._journal_action(action),
            )
            for recovery_outcome in verified_recoveries:
                try:
                    lesson = self.recovery_memory.remember(
                        action, step_index=step_index, workflow=self.workflow_context,
                        reason=recovery_outcome.reason,
                        lesson=recovery_outcome.metadata.get("lesson") or recovery_outcome.reason,
                        actions=recovery_outcome.metadata.get("actions", []),
                        completed_step=recovery_outcome.metadata.get("completed_step", False),
                        divergence=(self.last_divergence or {}).get("reason"),
                        journal_path=str(self.journal.path) if self.journal.path else None,
                    )
                    if lesson:
                        self.journal.append("recovery_lesson_saved", step_index=step_index,
                                            memory_path=str(self.recovery_memory.path), lesson=lesson)
                except OSError as exc:
                    self.journal.append("recovery_lesson_error", step_index=step_index, reason=str(exc))
            logger.info("✅ Step %s/%s verified", step_number, result.total_steps)
            if next_index < end_index and self.delay_between_actions:
                await asyncio.sleep(self.delay_between_actions)

        result.status = "RECOVERED_AND_RESUMED" if recovered else "MACRO_SUCCESS"
        logger.info(
            "🏁 Macro replay finished [%s] (%s/%s steps completed)",
            result.status,
            result.steps_completed,
            result.total_steps,
        )
        return result

    async def _observe_branch(self, action: dict, step_index: int) -> tuple[BranchChoice | None, str]:
        try:
            state = await self.get_current_state_snapshot()
        except Exception:
            state = None
        choice, reason = evaluate_branch(action["condition"], state)
        artifacts = await self._capture_artifacts(step_index, "branch", state) if state is not None else {}
        self.journal.append("branch_decision", index=step_index, taken=choice, reason=reason, **artifacts)
        return choice, reason

    async def replay_macro(
        self,
        macro_data: Dict[str, Any],
        start_from_step: int = 0,
        max_steps: Optional[int] = None,
    ) -> bool:
        """Backward-compatible boolean wrapper around :meth:`replay_macro_result`."""
        return (
            await self.replay_macro_result(
                macro_data, start_from_step=start_from_step, max_steps=max_steps
            )
        ).success

    def completion_verifier(self, action):
        """Use a domain verifier only when the action has no explicit post-state."""
        spec = self.action_specs.get(action_name(action))
        return spec.verify_completion if spec and not action.get("post_state") else None

    @staticmethod
    def _recovery_expected_state(action, next_action, completed):
        if completed:
            return action.get("post_state") or (next_action or {}).get("pre_state") or {}
        return action.get("pre_state") or {}

    def _recovery_rejoin_evidence(self, action, next_action, state, *, completed):
        """Evaluate the current checkpoint without polling or operating the device."""
        if action_name(action) == "assert_scoped_field":
            if completed:
                return False, "assertions cannot be completed by recovery; executor must re-verify"
            if not (action.get("page_anchors") or (action.get("pre_state") or {}).get("nodes")):
                return False, "assertion rejoin requires page_anchors or pre_state node evidence"
            verdict = evaluate_scoped_assertion(action, state)
            if verdict.failure_code in {"OBSERVATION_UNAVAILABLE", "WRONG_PAGE"}:
                return False, verdict.reason
            if action.get("page_anchors"):
                return True, "assertion page ready for original-rule re-verification"
        if completed and (verifier := self.completion_verifier(action)):
            return verifier(self, action, next_action, state)
        expected = self._recovery_expected_state(action, next_action, completed)
        markers = recovery_page_markers(expected)
        observed_markers = recovery_page_markers(state)
        if completed:
            markers -= recovery_page_markers(action.get("pre_state") or {})
            if not markers:
                return False, "completion requires distinct UI evidence"
        if not expected.get("nodes") and not expected.get("phone_state"):
            return False, "rejoin requires matchable state evidence"
        phone = state.get("phone_state") or {}
        if any(value and phone.get(key) != value
               for key, value in (expected.get("phone_state") or {}).items()
               if key in {"package", "activity"}):
            return False, "required app context was not observed"
        match = compare_states(expected, state, self.state_threshold)
        if not match.matches:
            return False, match.reason
        if markers and not markers.intersection(observed_markers):
            return False, "page evidence was not observed"
        if not completed:
            kind = action.get("action_type", action.get("type"))
            if kind == "tap_selector":
                selector = action.get("selector") or {}
                nodes = [node for node in state.get("nodes", []) if selector and all(
                    node.get(key) == value for key, value in selector.items()
                )]
                if len(nodes) != 1 or not usable_tap_target(nodes[0]):
                    return False, "replay selector is absent, ambiguous, or disabled"
            elif not markers:
                return False, "package-only guard cannot establish a replay checkpoint"
            if reason := self._action_readiness_error(action, state):
                return False, reason
        return True, match.reason

    async def _verify_recovery_rejoin(self, outcome, action, next_action, step_index, *, phase="pre"):
        """Verify the proposed checkpoint using a fresh observation, not model claims."""
        completed = outcome.metadata.get("completed_step") is True
        observed = None
        if self._is_high_risk(action):
            verified, reason = False, "high-risk actions cannot be recovered by the agent"
        elif not completed and (outcome.metadata.get("side_effect_executed") or phase == "post"):
            verified, reason = False, "already dispatched action requires completion verification"
        else:
            try:
                observed = await self.get_current_state_snapshot()
            except Exception:
                observed = {}
            verified, reason = self._recovery_rejoin_evidence(
                action, next_action, observed, completed=completed
            )
        artifacts = await self._capture_artifacts(
            step_index, f"recovery-verify-{time.time_ns()}", observed
        )
        self.journal.append("recovery_verified", step_index=step_index, verified=verified,
                            completed_step=completed, reason=reason, phase=phase, **artifacts)
        if verified and completed and self.completion_verifier(action):
            spec = self.action_specs[action_name(action)]
            if spec.record_completion:
                spec.record_completion(self, action)
        if verified and outcome.metadata.get("automatic_rejoin"):
            logger.info("↪️ Recovery verified; macro resumes at step %s", step_index + (2 if completed else 1))
        return verified, observed, completed

    async def _attempt_step_recovery(self, result, description, action):
        divergence = self.last_divergence
        step_index = divergence["step_index"]
        result.recovery_attempts += 1
        outcome = await self._run_recovery(
            description=description, divergence=divergence,
            current_state=divergence["observed_state"], remaining_actions=divergence["remaining_actions"],
            failed_step_index=step_index, failed_step_action=action,
            guarded_step=self._tap_readiness_for(action) is not None,
            last_verified_checkpoint=result.last_verified_checkpoint,
            recovery_attempts=result.recovery_attempts,
            recovery_budget={"max_recoveries": self.max_recoveries,
                             "max_actions": self.max_recovery_actions,
                             "max_seconds": self.max_recovery_seconds},
        )
        result.llm_calls += outcome.llm_calls
        self.journal.append("recovery", step_index=step_index, status=outcome.status,
                            reason=outcome.reason, agent_actions=outcome.agent_actions,
                            llm_calls=outcome.llm_calls, metadata=outcome.metadata)
        return outcome

    async def _run_recovery(self, **context: Any) -> RecoveryOutcome:
        budget = context.get("recovery_budget") or {}
        logger.warning(
            "🤖 AI recovery attempt %s/%s on step %s (≤%s actions, ≤%ss): started",
            context.get("recovery_attempts"),
            budget.get("max_recoveries"),
            (context.get("failed_step_index") or 0) + 1,
            budget.get("max_actions"),
            budget.get("max_seconds"),
        )
        action = context.get("failed_step_action") or {}
        context.update(
            workflow_context=self.workflow_context,
            workflow_steps=getattr(self, "_workflow_steps", []),
            step_notes=step_context(context.get("failed_step_index", 0), action),
            recovery_lessons=self.recovery_memory.for_step(action),
        )
        self._recovery_progress = {}
        try:
            if self.max_recovery_seconds <= 0:
                outcome = RecoveryOutcome.unrecoverable("recovery time budget is zero")
            else:
                outcome = await asyncio.wait_for(
                    self.recovery_runner(**context), timeout=self.max_recovery_seconds
                )
        except asyncio.TimeoutError:
            outcome = RecoveryOutcome.unknown_outcome(
                "recovery time budget exhausted; inspect the last action before retrying",
                **self._recovery_progress,
            )
            self.journal.append("recovery_timeout", reason=outcome.reason, **self._recovery_progress)
        if isinstance(outcome, RecoveryOutcome):
            pass
        elif isinstance(outcome, dict):
            outcome = RecoveryOutcome(**outcome)
        else:
            outcome = RecoveryOutcome.unrecoverable(
                "recovery runner must return RecoveryOutcome"
            )
        logger.warning("🤖 Recovery %s: %s", outcome.status, outcome.reason)
        return outcome

    def _is_high_risk(self, action: Dict[str, Any]) -> bool:
        return is_high_risk_action(action, self.action_specs)

    async def _replay_text_input(self, driver, text, action, before):
        """Verify the intended field by identity even when typing reflows the UI."""
        clear = action.get("clear", False)
        x, y = action.get("target_x"), action.get("target_y")
        targeted = x is not None and y is not None
        target = self._input_target_at_point(before, int(x), int(y)) if targeted else None
        if targeted:
            if await driver.tap(int(x), int(y)) is False:
                return False
            await asyncio.sleep(float(action.get("settle_seconds", 0.5)))
        logger.info("⌨️  Inputting text: '%s'", text)
        if await driver.input_text(text, clear) is False:
            return False
        if not targeted:
            return True
        await asyncio.sleep(float(action.get("settle_seconds", 0.8)))
        observed = await self.get_current_state_snapshot()
        observed = await self._wait_for_input_target(observed, target, action)
        if self._point_text_matches(observed, int(x), int(y), text, target=target):
            return True
        if not clear:
            return False
        if target:
            matches = self._input_target_matches(observed, target)
            if len(matches) != 1:
                logger.warning("Input target is absent or ambiguous after typing; refusing retry")
                return False
            bounds = matches[0].get("bounds") or {}
            if bounds.get("center_x") is None or bounds.get("center_y") is None:
                return False
            x, y = bounds["center_x"], bounds["center_y"]
        logger.warning("%s: text did not land on first try; retrying", action.get("action_type"))
        if await driver.tap(int(x), int(y)) is False:
            return False
        await asyncio.sleep(float(action.get("settle_seconds", 0.5)))
        if await driver.input_text(text, clear) is False:
            return False
        await asyncio.sleep(float(action.get("settle_seconds", 0.8)))
        observed = await self.get_current_state_snapshot()
        observed = await self._wait_for_input_target(observed, target, action)
        return self._point_text_matches(observed, int(x), int(y), text, target=target)

    async def _wait_for_input_target(self, observed, target, action):
        """Let transient overlays settle before classifying a tracked field as ambiguous."""
        if not target:
            return observed
        timeout = max(0.0, min(float(action.get("target_ready_seconds", 8)), 15.0))
        deadline = time.monotonic() + timeout
        while True:
            count = len(self._input_target_matches(observed, target))
            if count == 1:
                return observed
            remaining = deadline - time.monotonic()
            self.journal.append(
                "input_target_observation", target=target, target_matches=count,
                waiting=remaining > 0,
                reason="input target is absent" if count == 0 else "input target is ambiguous",
            )
            if remaining <= 0:
                return observed
            await asyncio.sleep(min(0.25, remaining))
            observed = await self.get_current_state_snapshot()

    @staticmethod
    def _input_target_at_point(state, x, y):
        candidates = []
        for node in state.get("nodes", []):
            kind = str(node.get("class") or "").lower()
            if not node.get("resource_id") or not any(
                token in kind for token in ("edittext", "textfield", "textinput")
            ):
                continue
            bounds = node.get("bounds") or {}
            try:
                if bounds["left"] <= x <= bounds["right"] and bounds["top"] <= y <= bounds["bottom"]:
                    area = (bounds["right"] - bounds["left"]) * (bounds["bottom"] - bounds["top"])
                    candidates.append((area, node))
            except (KeyError, TypeError):
                continue
        if not candidates:
            return None
        smallest = min(area for area, _ in candidates)
        identities = {(node["resource_id"], node.get("class"))
                      for area, node in candidates if area == smallest}
        if len(identities) != 1:
            return None
        resource_id, kind = identities.pop()
        return {"resource_id": resource_id, "class": kind}

    @staticmethod
    def _input_target_matches(state, target):
        return [node for node in state.get("nodes", [])
                if all(node.get(key) == value for key, value in target.items())]

    @staticmethod
    def _point_text_matches(
        state: Dict[str, Any], x: int, y: int, text: str, *, target=None
    ) -> bool:
        """Check the identified field, falling back to the point when no identity is known."""
        if target:
            matches = MacroPlayer._input_target_matches(state, target)
            return len(matches) == 1 and str(matches[0].get("text") or "").strip() == text
        for node in state.get("nodes", []):
            bounds = node.get("bounds") or {}
            try:
                inside = (
                    bounds["left"] <= x <= bounds["right"]
                    and bounds["top"] <= y <= bounds["bottom"]
                )
            except (KeyError, TypeError, ValueError):
                continue
            if inside and str(node.get("text") or "").strip() == text:
                return True
        return False

    async def resolve_secret(self, secret_id: Optional[str]) -> Optional[str]:
        if not secret_id:
            return None
        credential_manager = self._load_credential_manager()
        if credential_manager is None:
            return None
        try:
            return await credential_manager.resolve_key(secret_id)
        except Exception:
            logger.error("❌ Secret '%s' is not available", secret_id)
            return None

    @staticmethod
    def _failed_result(
        result: RunResult,
        offset: int,
        reason: str,
        *,
        status: Optional[str] = None,
    ) -> RunResult:
        result.status = status or (
            "BLOCKED" if "recovery" in reason or "human" in reason else "FAILED"
        )
        result.steps_completed = offset
        result.failure_reason = reason
        logger.error(
            "🛑 Macro replay interrupted [%s] (%s/%s steps completed): %s",
            result.status,
            result.steps_completed,
            result.total_steps,
            result.failure_reason,
        )
        return result


# Utility functions for convenience


async def replay_macro_file_result(
    macro_file_path: str,
    device_serial: str = None,
    delay_between_actions: float = 1.0,
    start_from_step: int = 0,
    max_steps: Optional[int] = None,
    on_mismatch: str = "stop",
    state_timeout: float = 5.0,
    state_threshold: float = 0.85,
    recovery_runner=None,
    *,
    action_set: ActionSet | None = None,
) -> RunResult:
    """
    Convenience function to replay a macro from a file.

    Args:
        macro_file_path: Path to the macro JSON file
        device_serial: Target device serial (optional)
        delay_between_actions: Delay between actions in seconds
        start_from_step: Step to start from (0-based)
        max_steps: Maximum steps to execute

    Returns:
        Structured run result.
    """
    player = MacroPlayer(
        device_serial=device_serial,
        delay_between_actions=delay_between_actions,
        on_mismatch=on_mismatch,
        state_timeout=state_timeout,
        state_threshold=state_threshold,
        recovery_runner=recovery_runner,
        action_set=action_set,
    )

    try:
        macro_data = player.load_macro_from_file(macro_file_path)
        return await player.replay_macro_result(
            macro_data, start_from_step=start_from_step, max_steps=max_steps
        )
    except Exception as e:
        logger.error(f"❌ Error replaying macro file {macro_file_path}: {e}")
        return RunResult(status="FAILED", failure_reason=str(e))


async def replay_macro_file(
    macro_file_path: str,
    device_serial: str = None,
    delay_between_actions: float = 1.0,
    start_from_step: int = 0,
    max_steps: Optional[int] = None,
    on_mismatch: str = "stop",
    state_timeout: float = 5.0,
    state_threshold: float = 0.85,
    *,
    action_set: ActionSet | None = None,
) -> bool:
    """Backward-compatible boolean wrapper for file replay."""
    result = await replay_macro_file_result(
        macro_file_path,
        device_serial=device_serial,
        delay_between_actions=delay_between_actions,
        start_from_step=start_from_step,
        max_steps=max_steps,
        on_mismatch=on_mismatch,
        state_timeout=state_timeout,
        state_threshold=state_threshold,
        action_set=action_set,
    )
    return result.success


async def replay_macro_folder(
    trajectory_folder: str,
    device_serial: str = None,
    delay_between_actions: float = 1.0,
    start_from_step: int = 0,
    max_steps: Optional[int] = None,
    on_mismatch: str = "stop",
    state_timeout: float = 5.0,
    state_threshold: float = 0.85,
    *,
    action_set: ActionSet | None = None,
) -> bool:
    """
    Convenience function to replay a macro from a trajectory folder.

    Args:
        trajectory_folder: Path to the trajectory folder containing macro.json
        device_serial: Target device serial (optional)
        delay_between_actions: Delay between actions in seconds
        start_from_step: Step to start from (0-based)
        max_steps: Maximum steps to execute

    Returns:
        True if replay was successful, False otherwise
    """
    player = MacroPlayer(
        device_serial=device_serial,
        delay_between_actions=delay_between_actions,
        on_mismatch=on_mismatch,
        state_timeout=state_timeout,
        state_threshold=state_threshold,
        action_set=action_set,
    )

    try:
        macro_data = player.load_macro_from_folder(trajectory_folder)
        return await player.replay_macro(
            macro_data, start_from_step=start_from_step, max_steps=max_steps
        )
    except Exception as e:
        logger.error(f"❌ Error replaying macro folder {trajectory_folder}: {e}")
        return False

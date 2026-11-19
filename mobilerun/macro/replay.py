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
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Dict, Optional

from mobilerun_core_local.driver.android import AndroidDriver

from mobilerun.agent.utils.trajectory import Trajectory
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
)
from mobilerun.tools.filters import DetailedFilter
from mobilerun.tools.formatters import IndexedFormatter
from mobilerun.tools.ui.provider import AndroidStateProvider

logger = logging.getLogger(__name__)

# Reverse map for legacy key_press macro entries
_KEYCODE_TO_BUTTON = {4: "back", 3: "home", 66: "enter"}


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
        max_recovery_seconds: float = 180.0,
        app_package: Optional[str] = None,
        recovery_memory_path: Optional[str] = None,
        workflow_context: Optional[Dict[str, Any]] = None,
    ):
        """
        Initialize the MacroPlayer.

        Args:
            device_serial: Serial number of the target device. If None, uses ANDROID_SERIAL or the only connected device.
            delay_between_actions: Delay in seconds between each action (default: 1.0s)
        """
        self.device_serial = device_serial
        self.delay_between_actions = delay_between_actions
        self.on_mismatch = on_mismatch
        self.state_timeout = state_timeout
        self.state_threshold = state_threshold
        self.state_poll_interval = state_poll_interval
        self.handoff_runner = handoff_runner or run_agent_handoff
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
        self.state_provider = None
        self._auto_state_provider = False
        self.driver: AndroidDriver | None = None
        self.credential_manager = None
        self._credential_load_error: Optional[str] = None

    async def _initialize_driver(self) -> AndroidDriver:
        """Initialize AndroidDriver for the target device."""
        if self.driver is None:
            self.driver = AndroidDriver(serial=self.device_serial)
            await self.driver.connect()
            if getattr(self.driver, "portal", None) is None:
                # The Portal HTTP server may not be listening yet (e.g. the
                # accessibility service was just (re)enabled or the app was
                # killed). Launch the app, give it a moment, then reconnect;
                # without Portal, state falls back to flaky uiautomator dumps.
                try:
                    device = getattr(self.driver, "device", None)
                    if device is not None:
                        await device.shell("monkey -p com.mobilerun.portal 1")
                        await asyncio.sleep(5.0)
                except Exception:
                    logger.debug("Portal app launch attempt failed", exc_info=True)
                retry_driver = AndroidDriver(serial=self.device_serial)
                try:
                    await retry_driver.connect()
                    if getattr(retry_driver, "portal", None) is not None:
                        self.driver = retry_driver
                        if self.app_package and getattr(self.driver, "device", None) is not None:
                            await self.driver.device.shell(f"monkey -p {self.app_package} 1")
                            await asyncio.sleep(1.0)
                except Exception:
                    logger.debug("Portal retry connect failed", exc_info=True)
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
        self, pre_state: Optional[Dict[str, Any]], step_number: int
    ) -> tuple[bool, Optional[Dict[str, Any]], Optional[StateMatchResult]]:
        if not pre_state:
            return True, None, None

        deadline = time.monotonic() + self.state_timeout
        last_state = None
        last_result = None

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
                    return False, None, None
                await asyncio.sleep(self.state_poll_interval)
                continue
            result = compare_states(pre_state, current_state, self.state_threshold)
            if result.matches:
                return True, current_state, result

            last_state = current_state
            last_result = result
            if time.monotonic() >= deadline:
                logger.error(
                    "State mismatch before step %s: %s", step_number, result.reason
                )
                return False, last_state, last_result

            await asyncio.sleep(self.state_poll_interval)

    @staticmethod
    def _describe_action(action: Dict[str, Any]) -> str:
        """Short console-friendly description that never reveals secret values."""
        action_type = action.get("action_type", action.get("type", "unknown"))
        if action_type == "tap_selector":
            selector = action.get("selector") or {}
            detail = str(selector.get("text") or selector.get("resource_id") or "")
        elif action_type == "ensure_broker_session":
            detail = str(action.get("broker_name") or "")
        elif action_type == "type_secret":
            detail = str(action.get("secret_id") or "")
        elif action_type in {"verify_money_sum", "verify_order_status",
                             "verify_nodes_text_equal", "cancel_active_order"}:
            detail = str(action.get("label") or action.get("phase") or "")
        elif action_type == "wait":
            detail = f"{action.get('duration', 1.0)}s"
        else:
            detail = ""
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
        self, step_index: int, phase: str, state: Optional[Dict[str, Any]]
    ) -> Dict[str, str]:
        """Persist a state and screenshot without making artifact failure fatal."""
        artifacts: Dict[str, str] = {}
        if state is not None:
            snapshot_path = self._write_snapshot(step_index, phase, state)
            if snapshot_path:
                artifacts["state_path"] = snapshot_path
        if self.artifacts_dir is None:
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
        return relative_path

    async def replay_action(
        self, action: Dict[str, Any], current_state: Optional[Dict[str, Any]] = None
    ) -> bool:
        """
        Replay a single action.

        Args:
            action: Action dictionary containing type and parameters

        Returns:
            True if action was executed successfully, False otherwise
        """
        driver = await self._initialize_driver()
        action_type = action.get("action_type", action.get("type", "unknown"))

        try:
            if action_type == "start_app":
                package = action.get("package")
                activity = action.get("activity", None)
                if package and getattr(driver, "device", None) is not None:
                    # ``monkey`` reliably starts apps whose launcher activity
                    # has an intermediate splash screen; it also avoids
                    # resuming a stale transaction page between workflow runs.
                    await driver.device.shell(f"am force-stop {package}")
                    result = await driver.device.shell(f"monkey -p {package} 1")
                else:
                    result = await driver.start_app(package, activity)
                if isinstance(result, str) and result.lower().startswith("failed"):
                    return False
                await asyncio.sleep(5.0)
                return result is not False

            elif action_type == "stop_app":
                package = action.get("package") or self.app_package
                if not package:
                    logger.error("❌ stop_app requires a package")
                    return False
                result = await driver.stop_app(package)
                if isinstance(result, str) and result.lower().startswith("failed"):
                    return False
                return result is not False

            elif action_type == "tap_selector":
                selector = action.get("selector") or {}
                state = current_state or await self.get_current_state_snapshot()
                skip_selectors = action.get("skip_when_visible") or []
                if isinstance(skip_selectors, dict):
                    skip_selectors = [skip_selectors]
                for skip in skip_selectors:
                    skip_matches = [
                        node
                        for node in state.get("nodes", [])
                        if all(node.get(key) == value for key, value in skip.items())
                    ]
                    if skip_matches:
                        logger.info(
                            "⏭️ Skipping tap on %s; skip selector visible: %s",
                            selector,
                            skip,
                        )
                        return True
                matches = [
                    node
                    for node in state.get("nodes", [])
                    if all(node.get(key) == value for key, value in selector.items())
                ]
                if not matches and action.get("optional"):
                    logger.info(
                        "⏭️ Optional tap selector %s matched nothing; skipping",
                        selector,
                    )
                    return True
                if len(matches) != 1:
                    logger.error(
                        "❌ Selector matched %s nodes; refusing ambiguous tap: %s",
                        len(matches),
                        selector,
                    )
                    return False
                bounds = matches[0].get("bounds") or {}
                if "center_x" not in bounds or "center_y" not in bounds:
                    return False
                logger.info(
                    "🫰 Tapping selector %s at (%s, %s)",
                    selector,
                    bounds["center_x"],
                    bounds["center_y"],
                )
                result = await driver.tap(bounds["center_x"], bounds["center_y"])
                return result is not False

            elif action_type == "tap":
                x = action.get("x", 0)
                y = action.get("y", 0)
                logger.info(f"🫰 Tapping at ({x}, {y})")
                result = await driver.tap(x, y)
                return result is not False

            elif action_type == "swipe":
                start_x = action.get("start_x", 0)
                start_y = action.get("start_y", 0)
                end_x = action.get("end_x", 0)
                end_y = action.get("end_y", 0)
                duration_ms = action.get("duration_ms", 300)

                logger.info(
                    f"👆 Swiping from ({start_x}, {start_y}) to ({end_x}, {end_y}) in {duration_ms}ms"
                )
                await driver.swipe(start_x, start_y, end_x, end_y, duration_ms)
                # Additional wait after swipe for UI to settle
                await asyncio.sleep(2)
                return True

            elif action_type == "drag":
                start_x = action.get("start_x", 0)
                start_y = action.get("start_y", 0)
                end_x = action.get("end_x", 0)
                end_y = action.get("end_y", 0)
                duration = action.get(
                    "duration", action.get("duration_ms", 300) / 1000.0
                )

                logger.info(
                    f"👆 Dragging from ({start_x}, {start_y}) to ({end_x}, {end_y})"
                )
                await driver.drag(start_x, start_y, end_x, end_y, duration)
                return True

            elif action_type == "input_text":
                return await self._replay_text_input(
                    driver, action.get("text", ""), action, current_state or {}
                )

            elif action_type == "input_node_text":
                # Deterministic copy of another visible node's text into the
                # focused/typed field (e.g. mirror the displayed limit-down
                # price into the price box). No model involvement. The source
                # node may load asynchronously (market data), so poll briefly.
                source_selector = action.get("source_selector") or {}
                deadline = time.monotonic() + float(action.get("source_wait_seconds", 10.0))
                matches = []
                while True:
                    state = current_state or await self.get_current_state_snapshot()
                    matches = [
                        node
                        for node in state.get("nodes", [])
                        if all(node.get(key) == value for key, value in source_selector.items())
                    ]
                    if matches or time.monotonic() >= deadline:
                        break
                    current_state = None
                    await asyncio.sleep(0.5)
                if len(matches) != 1:
                    logger.error(
                        "❌ input_node_text source selector matched %s nodes: %s",
                        len(matches),
                        source_selector,
                    )
                    return False
                text = str(matches[0].get("text") or "").strip()
                if not text:
                    logger.error("❌ input_node_text source node has empty text")
                    return False
                return await self._replay_text_input(
                    driver, text, {**action, "clear": action.get("clear", True)}, state
                )

            elif action_type == "verify_nodes_text_equal":
                # Exact code-side equality check between two visible nodes.
                # Unlike similarity-based post_state matching, this is binary:
                # texts must match character for character.
                source_selector = action.get("source_selector") or {}
                point = action.get("point") or {}
                state = current_state or await self.get_current_state_snapshot()
                nodes = state.get("nodes", [])
                source_matches = [
                    node
                    for node in nodes
                    if all(node.get(key) == value for key, value in source_selector.items())
                ]
                if len(source_matches) != 1:
                    logger.error(
                        "❌ verify source selector matched %s nodes: %s",
                        len(source_matches),
                        source_selector,
                    )
                    return False
                source_text = str(source_matches[0].get("text") or "").strip()

                target_x = point.get("x")
                target_y = point.get("y")
                target_node = None
                target_area = None
                for node in nodes:
                    bounds = node.get("bounds") or {}
                    try:
                        inside = (
                            bounds["left"] <= int(target_x) <= bounds["right"]
                            and bounds["top"] <= int(target_y) <= bounds["bottom"]
                        )
                    except (KeyError, TypeError, ValueError):
                        continue
                    if not inside:
                        continue
                    text_value = str(node.get("text") or "").strip()
                    if not text_value:
                        continue
                    area = (bounds["right"] - bounds["left"]) * (
                        bounds["bottom"] - bounds["top"]
                    )
                    # The point usually lies inside nested containers; the
                    # smallest visible node containing it is the real target.
                    if target_node is None or area < target_area:
                        target_node = node
                        target_area = area
                if target_node is None:
                    logger.error(
                        "❌ verify point (%s, %s) hit no node with text", target_x, target_y
                    )
                    return False
                target_text = str(target_node.get("text") or "").strip()
                verified = source_text == target_text
                self.journal.append(
                    "node_text_verification",
                    label=action.get("label", "node text equality"),
                    source_text=source_text,
                    target_text=target_text,
                    verified=verified,
                )
                if not verified:
                    logger.error(
                        "❌ verify_nodes_text_equal mismatch: %r != %r",
                        source_text,
                        target_text,
                    )
                    return False
                logger.info("✅ verify_nodes_text_equal: %r", source_text)
                return True

            elif action_type == "verify_money_sum":
                # Code-side arithmetic check for visible money cells. Points
                # identify the smallest text node containing each amount; this
                # avoids depending on a model's numeric reasoning.
                state = current_state or await self.get_current_state_snapshot()
                source_values = []
                source_details = []
                for source in action.get("sources", []):
                    node = self._money_node_at_point(state, source)
                    if node is None:
                        raise ValueError(f"money source point matched no text node: {source}")
                    value = self._parse_money(str(node.get("text") or ""))
                    source_values.append(value)
                    source_details.append(
                        {
                            "label": source.get("label"),
                            "point": {"x": source.get("x"), "y": source.get("y")},
                            "text": node.get("text"),
                            "value": float(value),
                        }
                    )
                target_node = self._money_node_at_point(state, action.get("target") or {})
                if target_node is None:
                    raise ValueError("money target point matched no text node")
                target_text = str(target_node.get("text") or "")
                target_value = self._parse_money(target_text)
                tolerance = max(Decimal("0"), Decimal(str(action.get("tolerance", 0.01))))
                calculated = sum(source_values, Decimal("0.00"))
                difference = calculated - target_value
                verified = abs(difference) <= tolerance
                evidence = {
                    "sources": source_details,
                    "target_text": target_text,
                    "target_value": float(target_value),
                    "calculated_value": float(calculated),
                    "difference": float(difference),
                    "tolerance": float(tolerance),
                    "verified": verified,
                }
                self.journal.append(
                    "money_verification",
                    label=action.get("label", "money sum"),
                    **evidence,
                )
                if not verified:
                    logger.error(
                        "❌ money sum mismatch: %s vs %s (difference %s)",
                        calculated,
                        target_value,
                        difference,
                    )
                    return bool(action.get("continue_on_mismatch", action.get("record_only", False)))
                logger.info("✅ money sum verified: %s", calculated)
                return True

            elif action_type == "verify_order_status":
                def match_order_status(state_now):
                    raw_statuses = action.get("status_texts", [])
                    if isinstance(raw_statuses, str):
                        raw_statuses = raw_statuses.split("|")
                    expected = [str(value).strip() for value in raw_statuses if str(value).strip()]
                    mode = action.get("match_mode", "contains")
                    raw_targets = action.get("target_texts", [])
                    if isinstance(raw_targets, str):
                        raw_targets = raw_targets.split("|")
                    target_texts = [str(value).strip() for value in raw_targets if str(value).strip()]
                    target_nodes = []
                    if target_texts:
                        target_nodes = [
                            node
                            for node in state_now.get("nodes", [])
                            if any(self._status_matches(str(node.get("text") or "").strip(), target, mode) for target in target_texts)
                        ]
                    matches = []
                    observed_candidates = []
                    phase_keywords = {
                        "pending": ("申报", "未报"),
                        "cancelled": ("撤单", "已撤", "待撤"),
                    }.get(action.get("phase"), ())
                    for node in state_now.get("nodes", []):
                        text = str(node.get("text") or "").strip()
                        if not text:
                            continue
                        if target_texts and not target_nodes:
                            continue
                        if target_texts and target_nodes:
                            bounds = node.get("bounds") or {}
                            try:
                                node_center_y = (int(bounds["top"]) + int(bounds["bottom"])) / 2
                                in_target_row = any(
                                    abs(node_center_y - ((int(target.get("bounds", {}).get("top", 0)) + int(target.get("bounds", {}).get("bottom", 0))) / 2)) <= 140
                                    for target in target_nodes
                                )
                            except (TypeError, ValueError):
                                in_target_row = False
                            if not in_target_row:
                                continue
                            # Lists are newest-first. An older row for the same
                            # instrument must not prove this order's outcome.
                            row_centers = [
                                (int(target.get("bounds", {}).get("top", 0))
                                 + int(target.get("bounds", {}).get("bottom", 0))) / 2
                                for target in target_nodes
                            ]
                            nearest_row = min(row_centers, key=lambda y: abs(node_center_y - y))
                            if nearest_row != min(row_centers):
                                continue
                        if phase_keywords and any(keyword in text for keyword in phase_keywords):
                            observed_candidates.append(text)
                        if any(self._status_matches(text, candidate, mode) for candidate in expected):
                            matches.append(text)
                    return expected, target_texts, target_nodes, matches, observed_candidates

                refresh_retries = min(3, max(0, int(action.get("refresh_retries", 1))))
                wait_seconds = min(60.0, max(0.0, float(action.get("status_wait_seconds", 0))))
                deadline = time.monotonic() + wait_seconds
                refreshes = 0
                polls = 0
                state = current_state or await self.get_current_state_snapshot()
                while True:
                    expected, target_texts, target_nodes, matches, observed_candidates = match_order_status(state)
                    verified = bool(matches)
                    if verified:
                        break
                    self.journal.append(
                        "order_status_poll",
                        phase=action.get("phase"),
                        target_found=bool(target_nodes),
                        observed_candidates=sorted(set(observed_candidates)),
                        poll=polls,
                        refreshes=refreshes,
                    )
                    # Refresh only the uniquely identified read-only control.
                    # Subsequent polls observe state; they never repeat a trade.
                    refresh_nodes = [
                        node for node in state.get("nodes", [])
                        if node.get("resource_id") == "com.hexin.plat.android:id/refresh_img"
                    ]
                    if refreshes < refresh_retries and len(refresh_nodes) == 1:
                        bounds = refresh_nodes[0].get("bounds") or {}
                        if await driver.tap(int(bounds["center_x"]), int(bounds["center_y"])) is False:
                            break
                        refreshes += 1
                        await asyncio.sleep(float(action.get("refresh_settle_seconds", 2.5)))
                    elif time.monotonic() < deadline:
                        interval = max(0.01, float(action.get("status_poll_seconds", 0.5)))
                        await asyncio.sleep(min(interval, deadline - time.monotonic()))
                    else:
                        break
                    polls += 1
                    state = await self.get_current_state_snapshot()
                self.journal.append(
                    "order_status_verification",
                    label=action.get("label", "order status"),
                    phase=action.get("phase"),
                    expected_statuses=expected,
                    target_texts=target_texts,
                    target_found=bool(target_nodes),
                    observed_statuses=sorted(set(matches)),
                    observed_candidates=sorted(set(observed_candidates)),
                    verified=verified,
                )
                if not verified:
                    logger.error("❌ order status not found: %s", expected)
                else:
                    logger.info("✅ order status verified: %s", sorted(set(matches)))
                return verified

            elif action_type == "ensure_broker_session":
                return await self._ensure_broker_session(action)

            elif action_type == "cancel_active_order":
                # Only cancel in the active section. A history header bounds the
                # search; multiple or zero current orders are refused rather
                # than guessed from lookalike history controls.
                state = current_state or await self.get_current_state_snapshot()
                target = self._active_cancel_target(state, action)
                if target is None:
                    raise ValueError("active order was not uniquely identifiable")
                bounds = target["bounds"]
                self.journal.append(
                    "cancel_target",
                    label=action.get("label", "active order"),
                    text=target.get("text"),
                    bounds=bounds,
                )
                result = await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
                if result is False:
                    return False
                await asyncio.sleep(float(action.get("settle_seconds", 1.0)))
                return True

            elif action_type == "type_secret":
                secret_id = action.get("secret_id")
                clear = action.get("clear", False)
                if not secret_id:
                    logger.error("❌ Secret macro action is missing secret_id")
                    return False

                credential_manager = self._load_credential_manager()
                if credential_manager is None:
                    detail = (
                        f": {self._credential_load_error}"
                        if self._credential_load_error
                        else ""
                    )
                    logger.error(
                        "❌ Cannot replay secret '%s'; no credentials are available%s",
                        secret_id,
                        detail,
                    )
                    return False

                try:
                    secret_value = await credential_manager.resolve_key(secret_id)
                except Exception as e:
                    logger.error("❌ Secret '%s' is not available: %s", secret_id, e)
                    return False

                logger.info("⌨️  Inputting secret: '%s'", secret_id)
                result = await driver.input_text(secret_value, clear)
                return result is not False

            elif action_type == "key_press":
                keycode = action.get("keycode", 0)
                button = _KEYCODE_TO_BUTTON.get(keycode)
                if button:
                    logger.info(f"🔘 Pressing button: {button}")
                    await driver.press_button(button)
                else:
                    logger.warning(f"⚠️  Unknown keycode {keycode}")
                    return False
                return True

            elif action_type == "button_press":
                button = action.get("button", "")
                logger.info(f"🔘 Pressing button: {button}")
                await driver.press_button(button)
                return True

            elif action_type == "back":
                logger.info("⬅️  Pressing back button")
                await driver.press_button("back")
                return True

            elif action_type == "wait":
                duration = action.get("duration", 1.0)
                logger.info(f"⏳ Waiting for {duration} seconds")
                await asyncio.sleep(duration)
                return True

            else:
                logger.warning(f"⚠️  Unknown action type: {action_type}")
                return False

        except Exception as e:
            logger.error(f"❌ Error executing action {action_type}: {e}")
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
        recovered = False
        recovery_attempts = 0
        side_effect_executed = False

        logger.info(f"🎬 Starting macro replay: '{description}'")
        logger.info(f"📊 Total actions to execute: {len(actions)} / {total_actions}")

        for offset, action in enumerate(actions):
            step_index = start_from_step + offset
            step_number = step_index + 1
            action_type = action.get("action_type", action.get("type", "unknown"))
            completed_by_recovery = False
            verified_recoveries = []
            next_action = all_actions[step_index + 1] if step_index + 1 < len(all_actions) else None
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

            while True:
                # Entry actions are responsible for establishing their own app
                # context; requiring the recorder's launcher snapshot here makes
                # replay depend on launcher layout, date widgets, and icons.
                if action_type in {"start_app", "wait", "ensure_broker_session"}:
                    # start_app establishes context; wait is deliberately a
                    # state-agnostic settling barrier. The next side-effecting
                    # action still performs the guarded precondition check.
                    current_state, match_result = None, None
                    state_matched = True
                else:
                    state_matched, current_state, match_result = await self.wait_for_pre_state(
                        action.get("pre_state"), step_number
                    )
                if state_matched:
                    artifacts = await self._capture_artifacts(step_index, "pre", current_state)
                    self.journal.append(
                        "observation",
                        index=step_index,
                        step=step_number,
                        phase="pre",
                        match_score=match_result.score if match_result else None,
                        match_reason=match_result.reason if match_result else None,
                        **artifacts,
                    )
                    break

                self.last_divergence = {
                    "step": step_number,
                    "step_index": step_index,
                    "action_type": action_type,
                    "reason": match_result.reason if match_result else "state mismatch",
                    "score": match_result.score if match_result else None,
                    "expected_pre_state": action.get("pre_state") or {},
                    "observed_state": current_state or {},
                    "last_verified_checkpoint": result.last_verified_checkpoint,
                    "remaining_actions": all_actions[step_index:],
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
                    return RunResult(
                        status="FALLBACK_COMPLETED" if fallback else "BLOCKED",
                        total_steps=len(actions),
                        steps_completed=offset,
                        llm_calls=1,
                        recovery_attempts=1,
                        last_verified_checkpoint=result.last_verified_checkpoint,
                        failure_reason=None if fallback else "agent handoff failed",
                        journal_path=result.journal_path,
                    )

                if self.on_mismatch != "recover":
                    return self._failed_result(result, offset, self.last_divergence["reason"])
                if recovery_attempts >= self.max_recoveries:
                    return self._failed_result(result, offset, "recovery budget exhausted")
                if self.recovery_runner is None:
                    return self._failed_result(
                        result, offset, "no scoped recovery runner configured"
                    )

                recovery_attempts += 1
                result.recovery_attempts = recovery_attempts
                outcome = await self._run_recovery(
                    description=description,
                    divergence=self.last_divergence,
                    current_state=current_state or {},
                    remaining_actions=all_actions[step_index:],
                    failed_step_index=step_index,
                    failed_step_action=action,
                    last_verified_checkpoint=result.last_verified_checkpoint,
                    recovery_attempts=recovery_attempts,
                    recovery_budget={
                        "max_recoveries": self.max_recoveries,
                        "max_actions": self.max_recovery_actions,
                        "max_seconds": self.max_recovery_seconds,
                    },
                )
                result.llm_calls += outcome.llm_calls
                if outcome.agent_actions > self.max_recovery_actions:
                    return self._failed_result(
                        result, offset, "recovery action budget exceeded"
                    )
                self.journal.append(
                    "recovery",
                    step_index=step_index,
                    status=outcome.status,
                    reason=outcome.reason,
                    agent_actions=outcome.agent_actions,
                    llm_calls=outcome.llm_calls,
                    metadata=outcome.metadata,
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
            success = completed_by_recovery or await self.replay_action(action, current_state=current_state)
            if not success and not self._is_high_risk(action) and self.on_mismatch == "recover":
                try:
                    failure_state = await self.get_current_state_snapshot()
                except Exception:
                    failure_state = current_state or {}
                self.last_divergence = {
                    "step": step_number,
                    "step_index": step_index,
                    "action_type": action_type,
                    "reason": f"action failed: {action_type}",
                    "score": None,
                    "expected_pre_state": action.get("pre_state") or {},
                    "observed_state": failure_state or {},
                    "last_verified_checkpoint": result.last_verified_checkpoint,
                    "remaining_actions": all_actions[step_index:],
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
                if recovery_attempts < self.max_recoveries and self.recovery_runner is not None:
                    recovery_attempts += 1
                    result.recovery_attempts = recovery_attempts
                    outcome = await self._run_recovery(
                        description=description,
                        divergence=self.last_divergence,
                        current_state=failure_state or {},
                        remaining_actions=all_actions[step_index:],
                        failed_step_index=step_index,
                        failed_step_action=action,
                        last_verified_checkpoint=result.last_verified_checkpoint,
                        recovery_attempts=recovery_attempts,
                        recovery_budget={
                            "max_recoveries": self.max_recoveries,
                            "max_actions": self.max_recovery_actions,
                            "max_seconds": self.max_recovery_seconds,
                        },
                    )
                    result.llm_calls += outcome.llm_calls
                    self.journal.append(
                        "recovery",
                        step_index=step_index,
                        status=outcome.status,
                        reason=outcome.reason,
                        agent_actions=outcome.agent_actions,
                        llm_calls=outcome.llm_calls,
                        metadata=outcome.metadata,
                    )
                    if outcome.recovered and outcome.agent_actions <= self.max_recovery_actions:
                        if outcome.status == "RECOVERED_TO_CHECKPOINT" and outcome.checkpoint != step_index:
                            return self._failed_result(result, offset, "unverified recovery checkpoint", status="BLOCKED")
                        rejoined, current_state, completed_by_recovery = await self._verify_recovery_rejoin(
                            outcome, action, next_action, step_index
                        )
                        if not rejoined:
                            return self._failed_result(result, offset, "recovery rejoin verification failed", status="BLOCKED")
                        verified_recoveries.append(outcome)
                        recovered = True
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
                self.journal.append(
                    "step",
                    index=step_index,
                    step=step_number,
                    status=status,
                    action_type=action_type,
                )
                return self._failed_result(
                    result,
                    offset,
                    f"{status.lower()}: action failed: {action_type}",
                    status=status,
                )

            if self._is_high_risk(action):
                side_effect_executed = True

            post_state = action.get("post_state")
            if post_state:
                verified, observed, post_match = await self.wait_for_pre_state(
                    post_state, step_number
                )
                artifacts = await self._capture_artifacts(step_index, "post", observed)
                self.journal.append(
                    "observation",
                    index=step_index,
                    step=step_number,
                    phase="post",
                    match_score=post_match.score if post_match else None,
                    match_reason=post_match.reason if post_match else None,
                    verified=verified,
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
                    step_index, "post", observed
                )
                self.journal.append(
                    "observation",
                    index=step_index,
                    step=step_number,
                    phase="post",
                    **artifacts,
                )
            if post_state:
                if not verified:
                    reason = post_match.reason if post_match else "postcondition failed"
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
            if offset < len(actions) - 1 and self.delay_between_actions:
                await asyncio.sleep(self.delay_between_actions)

        result.status = "RECOVERED_AND_RESUMED" if recovered else "MACRO_SUCCESS"
        result.recovery_attempts = recovery_attempts
        return result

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

    async def _verify_recovery_rejoin(self, outcome, action, next_action, step_index):
        """Only code-side evidence authorizes resuming or omitting a replay action."""
        completed = outcome.metadata.get("completed_step") is True
        if outcome.metadata.get("side_effect_executed") and not completed:
            self.journal.append("recovery_verified", step_index=step_index, verified=False,
                                completed_step=False, reason="side-effect action requires completion verification")
            return False, None, completed
        expected = action.get("pre_state") or {}
        distinctive = set()
        if completed:
            expected = action.get("post_state") or (next_action or {}).get("pre_state") or {}
            distinctive = self._recovery_page_markers(expected) - self._recovery_page_markers(
                action.get("pre_state") or {}
            )
            # Package-only guards and unchanged page markers cannot prove that
            # a step completed, even if incidental bounds/metadata changed.
            if not expected.get("nodes") or not distinctive:
                self.journal.append("recovery_verified", step_index=step_index, verified=False,
                                    completed_step=True, reason="completion requires distinct UI evidence")
                return False, None, completed
        verified, observed, match = await self.wait_for_pre_state(expected, step_index + 1)
        reason = match.reason if match else "no matching state"
        if not expected.get("nodes") and not (expected.get("phone_state") or {}):
            verified, reason = False, "rejoin requires matchable state evidence"
        if verified and any(
            value and (observed or {}).get("phone_state", {}).get(key) != value
            for key, value in (expected.get("phone_state") or {}).items()
            if key in {"package", "activity"}
        ):
            verified, reason = False, "required app context was not observed"
        if verified and completed and not (distinctive & self._recovery_page_markers(observed or {})):
            verified, reason = False, "distinct completion UI evidence was not observed"
        artifacts = await self._capture_artifacts(
            step_index, f"recovery-verify-{time.time_ns()}", observed
        )
        self.journal.append("recovery_verified", step_index=step_index, verified=verified,
                            completed_step=completed, reason=reason,
                            **artifacts)
        return verified, observed, completed

    @staticmethod
    def _recovery_page_markers(state):
        return {
            (node.get("resource_id"), node.get("text"), node.get("content_description"))
            for node in state.get("nodes", [])
            if node.get("resource_id") or node.get("text") or node.get("content_description")
        }

    async def _run_recovery(self, **context: Any) -> RecoveryOutcome:
        action = context.get("failed_step_action") or {}
        context.update(
            workflow_context=self.workflow_context,
            workflow_steps=getattr(self, "_workflow_steps", []),
            step_notes=step_context(context.get("failed_step_index", 0), action),
            recovery_lessons=self.recovery_memory.for_step(action),
        )
        self._recovery_progress = {}
        budget = context.get("recovery_budget") or {}
        logger.warning(
            "🤖 AI recovery attempt %s/%s on step %s (≤%s actions, ≤%ss)",
            context.get("recovery_attempts"),
            budget.get("max_recoveries"),
            (context.get("failed_step_index") or 0) + 1,
            budget.get("max_actions"),
            budget.get("max_seconds"),
        )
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

    @staticmethod
    def _is_high_risk(action: Dict[str, Any]) -> bool:
        if str(action.get("risk", "")).lower() == "high":
            return True
        action_type = action.get("action_type", action.get("type", ""))
        return action_type in {
            "cancel_active_order",
            "send",
            "submit",
            "purchase",
            "pay",
            "delete",
            "authorize",
            "confirm",
        }

    @staticmethod
    def _status_matches(text: str, candidate: str, mode: str) -> bool:
        """Match status text, allowing only the content inside parentheses to vary."""
        normalized_text = text.replace("（", "(").replace("）", ")")
        normalized_candidate = candidate.replace("（", "(").replace("）", ")")
        if "(*)" not in normalized_candidate:
            return (
                normalized_candidate in normalized_text
                if mode == "contains"
                else normalized_candidate == normalized_text
            )
        prefix, suffix = normalized_candidate.split("(*)", 1)
        pattern = re.escape(prefix) + r"\([^()]+\)" + re.escape(suffix)
        if mode == "contains":
            return re.search(pattern, normalized_text) is not None
        return re.fullmatch(pattern, normalized_text) is not None

    @staticmethod
    def _broker_nodes(state: Dict[str, Any], broker_name: str) -> list[Dict[str, Any]]:
        # 两种券商行：已添加账户列表（wt_multi_data_item_qs_name / txt_qsname）
        # 和全页券商选择列表（tv_wt_qs_list_item_label_title / sales_item_text，
        # 当天未登录过券商时点交易弹出）。
        return [
            node
            for node in state.get("nodes", [])
            if str(node.get("text") or "").strip() == broker_name
            and node.get("resource_id") in {
                "com.hexin.plat.android:id/wt_multi_data_item_qs_name",
                "com.hexin.plat.android:id/txt_qsname",
                "com.hexin.plat.android:id/tv_wt_qs_list_item_label_title",
                "com.hexin.plat.android:id/sales_item_text",
            }
        ]

    @staticmethod
    def _scroll_container_bounds(state: Dict[str, Any]) -> Optional[Dict[str, int]]:
        candidates = []
        for node in state.get("nodes", []):
            resource_id = str(node.get("resource_id") or "").lower()
            class_name = str(node.get("class") or node.get("class_name") or "").lower()
            if not any(token in resource_id or token in class_name for token in ("recycler", "scroll", "list")):
                continue
            bounds = node.get("bounds") or {}
            try:
                area = (int(bounds["right"]) - int(bounds["left"])) * (
                    int(bounds["bottom"]) - int(bounds["top"])
                )
            except (KeyError, TypeError, ValueError):
                continue
            if area > 0:
                candidates.append((area, bounds))
        if not candidates:
            return None
        return max(candidates, key=lambda item: item[0])[1]

    @staticmethod
    def _state_fingerprint(state: Dict[str, Any]) -> str:
        values = []
        for node in state.get("nodes", []):
            values.append(
                (
                    node.get("text"),
                    node.get("resource_id"),
                    tuple(sorted((node.get("bounds") or {}).items())),
                )
            )
        return json.dumps(values, ensure_ascii=False, sort_keys=True)

    async def _ensure_broker_session(self, action: Dict[str, Any]) -> bool:
        """Select and log into a broker when needed, while accepting an existing session."""
        driver = await self._initialize_driver()
        broker_name = str(action.get("broker_name") or "").strip()
        if not broker_name:
            return False

        async def state():
            # Wait for semantic navigation evidence, not just a package name
            # or node count: a splash screen and an ANR also have UI nodes.
            deadline = time.monotonic() + min(
                60.0, max(0.0, float(action.get("session_ready_seconds", 15.0)))
            )
            ready_ids = {
                "com.hexin.plat.android:id/title",
                "com.hexin.plat.android:id/page_title_view",
                "com.hexin.plat.android:id/qs_name",
                "com.hexin.plat.android:id/qs_name_text",
                "com.hexin.plat.android:id/txt_qsname",
                "com.hexin.plat.android:id/wt_multi_data_item_qs_name",
                "com.hexin.plat.android:id/weituo_edit_trade_password",
                "com.hexin.plat.android:id/account_info_view",
                "com.hexin.plat.android:id/account_layout",
                "com.hexin.plat.android:id/right_arrow_image",
                "com.hexin.plat.android:id/arrow_image",
                "com.hexin.plat.android:id/weituo_btn_login",
                "com.hexin.plat.android:id/ok_btn",
                # 全页券商选择列表（当天未登录过券商时点交易弹出，带搜索框）
                "com.hexin.plat.android:id/sales_list",
                "com.hexin.plat.android:id/tv_wt_qs_list_item_label_title",
            }
            empty_streak = 0
            polls = 0
            pokes = 0
            poke_every = max(1, int(action.get("poke_at_poll", 6)))
            max_pokes = max(0, int(action.get("max_foreground_pokes", 3)))
            while True:
                current = await self.get_current_state_snapshot()
                nodes = current.get("nodes", [])
                ready_hits = sum(
                    1 for node in nodes if node.get("resource_id") in ready_ids
                )
                if any(
                    node.get("resource_id") in ready_ids
                    and (node.get("resource_id") != "com.hexin.plat.android:id/title"
                         or str(node.get("text") or "").strip() == "交易")
                    for node in nodes
                ):
                    return current
                polls += 1
                # A busy app (splash, webview relayout) can stall the live
                # accessibility read, making Portal serve a stale cached
                # snapshot. Foregrounding the target app re-anchors the
                # window so live reads resume; it is idempotent and safe.
                if polls % poke_every == 0 and pokes < max_pokes and self.app_package:
                    pokes += 1
                    device = getattr(driver, "device", None)
                    if device is not None:
                        logger.info(
                            "🔜 Readiness stalled %s polls; bringing %s to front",
                            polls,
                            self.app_package,
                        )
                        try:
                            await device.shell(f"monkey -p {self.app_package} 1")
                        except Exception as exc:
                            logger.debug("foreground poke failed: %s", exc)
                        await asyncio.sleep(
                            float(action.get("poke_settle_seconds", 2.0))
                        )
                # A run of node-less snapshots means the accessibility channel
                # went dark, not that the app moved; fail fast and name it.
                empty_streak = empty_streak + 1 if not nodes else 0
                if empty_streak >= max(1, int(action.get("state_degraded_polls", 4))):
                    self.journal.append(
                        "broker_session", broker_name=broker_name, selected=False,
                        login_required=False, reason="state_observation_degraded",
                        observed_node_count=len(nodes),
                    )
                    return {}
                if time.monotonic() >= deadline:
                    self.journal.append(
                        "broker_session", broker_name=broker_name, selected=False,
                        login_required=False, reason="session_ui_not_ready",
                        observed_node_count=len(nodes),
                        observed_package=(
                            (current.get("phone_state") or {}).get("packageName")
                            or (current.get("phone_state") or {}).get("package")
                        ),
                        ready_node_count=ready_hits,
                    )
                    return {}
                await asyncio.sleep(max(0.01, float(action.get("session_poll_seconds", 0.5))))

        def nodes_with(current, predicate):
            return [node for node in current.get("nodes", []) if predicate(node)]

        current = await state()
        if not current:
            return False
        title_nodes = nodes_with(
            current,
            lambda node: str(node.get("text") or "").strip() == broker_name
            and node.get("resource_id") in {
                "com.hexin.plat.android:id/page_title_view",
                "com.hexin.plat.android:id/qs_name",
                "com.hexin.plat.android:id/qs_name_text",
                # 快速柜台(极速版) panel renders the broker name with this id
                # until the standard account panel finishes loading.
                "com.hexin.plat.android:id/txt_qsname",
            },
        )
        password_nodes = nodes_with(
            current,
            lambda node: node.get("resource_id") == "com.hexin.plat.android:id/weituo_edit_trade_password"
            or "交易密码" in str(node.get("text") or ""),
        )

        if not title_nodes and not password_nodes:
            transaction_nodes = nodes_with(
                current,
                lambda node: node.get("resource_id") == "com.hexin.plat.android:id/title"
                and str(node.get("text") or "").strip() == "交易",
            )
            if len(transaction_nodes) == 1:
                bounds = transaction_nodes[0].get("bounds") or {}
                await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
                await asyncio.sleep(float(action.get("settle_seconds", 1.0)))
                current = await state()
                if not current:
                    return False
            account_nodes = nodes_with(
                current,
                lambda node: node.get("resource_id") in {
                    "com.hexin.plat.android:id/right_arrow_image",
                    "com.hexin.plat.android:id/arrow_image",
                },
            )
            if not account_nodes:
                account_nodes = nodes_with(
                    current,
                    lambda node: node.get("resource_id") == "com.hexin.plat.android:id/account_info_view",
                )
            if not account_nodes:
                account_nodes = nodes_with(
                    current,
                    lambda node: node.get("resource_id") == "com.hexin.plat.android:id/account_layout",
                )
            if len(account_nodes) == 1:
                bounds = account_nodes[0].get("bounds") or {}
                await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
                await asyncio.sleep(float(action.get("settle_seconds", 1.0)))
                current = await state()
                if not current:
                    return False
            # Some app versions open directly on the broker list and expose
            # no account_info_view. Continue to the broker card lookup below.

        broker_nodes = self._broker_nodes(current, broker_name)
        # A null macro parameter means "use the default", not "disable".
        raw_scrolls = action.get("max_broker_scrolls")
        max_scrolls = (
            max(0, int(raw_scrolls)) if raw_scrolls is not None else 12
        )
        scroll_attempts = 0
        previous_fingerprint = self._state_fingerprint(current)
        while not broker_nodes and scroll_attempts < max_scrolls:
            # Never scroll a feed, splash screen or system dialog as though
            # it were the broker list. Require a visible broker-card resource.
            if not any(
                node.get("resource_id") in {
                    "com.hexin.plat.android:id/wt_multi_data_item_qs_name",
                    "com.hexin.plat.android:id/txt_qsname",
                    "com.hexin.plat.android:id/tv_wt_qs_list_item_label_title",
                    "com.hexin.plat.android:id/sales_item_text",
                }
                for node in current.get("nodes", [])
            ):
                logger.warning("🔍 broker search: no recognizable list rows; stopping")
                break
            container = self._scroll_container_bounds(current)
            bounds = container or {"left": 0, "top": 300, "right": 1080, "bottom": 2200}
            try:
                start_x = int((int(bounds["left"]) + int(bounds["right"])) / 2)
                start_y = max(int(bounds["top"]) + 80, int(bounds["bottom"]) - 180)
                end_y = min(int(bounds["bottom"]) - 80, int(bounds["top"]) + 260)
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("🔍 broker search: unusable container bounds: %s", exc)
                break
            if start_y <= end_y:
                logger.warning(
                    "🔍 broker search: container too small to swipe "
                    "(start %s ≤ end %s); stopping",
                    start_y,
                    end_y,
                )
                break
            if await driver.swipe(start_x, start_y, start_x, end_y, int(action.get("scroll_duration_ms", 500))) is False:
                logger.warning("🔍 broker search: swipe failed on the driver")
                break
            scroll_attempts += 1
            await asyncio.sleep(float(action.get("scroll_settle_seconds", 0.8)))
            current = await state()
            broker_nodes = self._broker_nodes(current, broker_name)
            fingerprint = self._state_fingerprint(current)
            self.journal.append(
                "broker_search",
                broker_name=broker_name,
                scroll_attempt=scroll_attempts,
                found=bool(broker_nodes),
            )
            if fingerprint == previous_fingerprint:
                break
            previous_fingerprint = fingerprint
        if len(broker_nodes) > 1:
            return False
        login_required = False
        if len(broker_nodes) == 1:
            bounds = broker_nodes[0].get("bounds") or {}
            screen_height = float((current.get("screen") or {}).get("height") or 0)
            center_y = bounds.get("center_y")
            # 贴近屏幕上下边缘的行是半遮挡的：点按无效甚至被当成滑动。
            # 先小幅滑动把目标行挪到屏幕中部，再用新坐标点按。
            if (
                screen_height
                and center_y is not None
                and (center_y > screen_height - 300 or center_y < 300)
            ):
                container = self._scroll_container_bounds(current)
                swipe_bounds = container or {
                    "left": 0, "top": 300, "right": 1080, "bottom": 2200,
                }
                try:
                    swipe_x = int((int(swipe_bounds["left"]) + int(swipe_bounds["right"])) / 2)
                    swipe_from = max(int(swipe_bounds["top"]) + 150, int(swipe_bounds["bottom"]) - 400)
                    swipe_to = min(int(swipe_bounds["bottom"]) - 150, int(swipe_bounds["top"]) + 500)
                except (KeyError, TypeError, ValueError):
                    swipe_x = swipe_from = swipe_to = None
                if swipe_x is not None and swipe_from > swipe_to:
                    logger.info(
                        "👆 Broker card %s sits near the screen edge (y=%s); "
                        "nudging the list before tapping",
                        broker_name,
                        center_y,
                    )
                    await driver.swipe(swipe_x, swipe_from, swipe_x, swipe_to, 400)
                    await asyncio.sleep(float(action.get("scroll_settle_seconds", 0.8)))
                    current = await state()
                    nudged = self._broker_nodes(current, broker_name)
                    if len(nudged) == 1:
                        broker_nodes = nudged
                        bounds = broker_nodes[0].get("bounds") or {}
            logger.info(
                "🫰 Selecting broker card %s at (%s, %s)",
                broker_name,
                bounds.get("center_x"),
                bounds.get("center_y"),
            )
            await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
            await asyncio.sleep(float(action.get("settle_seconds", 1.0)))
            current = await state()
            # 坐标可能陈旧或注入丢失：卡片点按后仍停在券商选择页时，
            # 用最新快照里的行坐标补点一次。
            re_tapped = False
            if current and any(
                node.get("resource_id") == "com.hexin.plat.android:id/sales_list"
                for node in current.get("nodes", [])
            ):
                fresh = self._broker_nodes(current, broker_name)
                if len(fresh) == 1 and not re_tapped:
                    re_tapped = True
                    fresh_bounds = fresh[0].get("bounds") or {}
                    logger.warning(
                        "🔁 Broker card tap did not navigate; re-tapping %s "
                        "at fresh (%s, %s)",
                        broker_name,
                        fresh_bounds.get("center_x"),
                        fresh_bounds.get("center_y"),
                    )
                    await driver.tap(
                        int(fresh_bounds["center_x"]), int(fresh_bounds["center_y"])
                    )
                    await asyncio.sleep(float(action.get("settle_seconds", 1.0)))
                    current = await state()
            password_nodes = nodes_with(
                current,
                lambda node: node.get("resource_id") == "com.hexin.plat.android:id/weituo_edit_trade_password"
                or "交易密码" in str(node.get("text") or ""),
            )

        if password_nodes:
            login_required = True
            secret_id = action.get("secret_id")

            async def submit_login() -> Optional[Dict[str, Any]]:
                """Type the secret and tap the single visible login control."""
                secret_value = await self._resolve_secret(secret_id)
                if secret_value is None:
                    return None
                result = await driver.input_text(secret_value, bool(action.get("clear", False)))
                if result is False:
                    return None
                state_now = await state()
                login_nodes = nodes_with(
                    state_now,
                    lambda node: node.get("resource_id") == "com.hexin.plat.android:id/weituo_btn_login",
                )
                if not login_nodes:
                    login_nodes = nodes_with(
                        state_now,
                        lambda node: node.get("resource_id") == "com.hexin.plat.android:id/keyboard_key_imeaction"
                        and str(node.get("text") or "").strip() == "登录",
                    )
                if len(login_nodes) != 1:
                    return None
                bounds = login_nodes[0].get("bounds") or {}
                await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
                await asyncio.sleep(float(action.get("login_settle_seconds", 3.0)))
                return await state()

            current = await submit_login()
            if current is None:
                return False
            # A broker gateway may answer the login with a modal (e.g.
            # 登录超时). Dismiss it and retry the bounded login once; the
            # retry stays a safe session action, never a trade side effect.
            for _ in range(max(0, int(action.get("login_dialog_retries", 1)))):
                dialog_nodes = nodes_with(
                    current,
                    lambda node: node.get("resource_id") == "com.hexin.plat.android:id/ok_btn",
                )
                if len(dialog_nodes) != 1:
                    break
                bounds = dialog_nodes[0].get("bounds") or {}
                await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
                await asyncio.sleep(float(action.get("login_settle_seconds", 3.0)))
                current = await state()
                password_nodes = nodes_with(
                    current,
                    lambda node: node.get("resource_id") == "com.hexin.plat.android:id/weituo_edit_trade_password"
                    or "交易密码" in str(node.get("text") or ""),
                )
                if not password_nodes:
                    break
                current = await submit_login()
                if current is None:
                    return False

        title_nodes = []
        for _ in range(max(1, int(action.get("login_settle_polls", 10)))):
            title_nodes = nodes_with(
                current,
                lambda node: str(node.get("text") or "").strip() == broker_name
                and node.get("resource_id") in {
                    "com.hexin.plat.android:id/page_title_view",
                    "com.hexin.plat.android:id/qs_name_text",
                    # 快速柜台(极速版) panel renders the broker name with this
                    # id until the standard account panel finishes loading.
                    "com.hexin.plat.android:id/txt_qsname",
                },
            )
            if title_nodes:
                break
            if not current:
                # state() timed out; polling a dark channel cannot recover.
                break
            await asyncio.sleep(float(action.get("login_poll_seconds", 0.5)))
            current = await state()
        logged_in = len(title_nodes) == 1
        self.journal.append(
            "broker_session",
            broker_name=broker_name,
            selected=logged_in,
            login_required=login_required,
        )
        return logged_in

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
        timeout = max(0.0, min(float(action.get("target_ready_seconds", 3)), 10.0))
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

    async def _resolve_secret(self, secret_id: Optional[str]) -> Optional[str]:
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
    def _bounds_top(bounds: Any) -> Optional[int]:
        if not isinstance(bounds, dict):
            return None
        try:
            return int(bounds["top"])
        except (KeyError, TypeError, ValueError):
            return None

    @classmethod
    def _active_cancel_target(cls, state: Dict[str, Any], action: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        nodes = state.get("nodes", [])
        history_text = str(action.get("history_header_text") or "其他")
        history_nodes = [node for node in nodes if str(node.get("text") or "") == history_text]
        history_top = None
        if len(history_nodes) == 1:
            history_top = cls._bounds_top(history_nodes[0].get("bounds"))
        elif not action.get("allow_missing_history_boundary", False):
            return None
        top_selector = action.get("content_top_selector") or {"text": "状态"}
        top_nodes = [
            node
            for node in nodes
            if all(node.get(key) == value for key, value in top_selector.items())
        ]
        if len(top_nodes) != 1:
            return None
        top_header = top_nodes[0].get("bounds") or {}
        try:
            content_top = int(top_header["bottom"])
        except (KeyError, TypeError, ValueError):
            return None
        raw_allowed = action.get("allowed_cancel_texts")
        if isinstance(raw_allowed, str):
            raw_allowed = raw_allowed.split("|")
        allowed_texts = set(raw_allowed or ["全撤", "撤买", "撤卖", "买入全部撤单", "卖出全部撤单", "买入撤单", "卖出撤单"])
        preferred = str(action.get("cancel_target_text") or "").strip()
        candidates = []
        for node in nodes:
            if str(node.get("text") or "") not in allowed_texts:
                continue
            if preferred and str(node.get("text") or "") != preferred:
                continue
            top = cls._bounds_top(node.get("bounds"))
            if top is None or top < content_top:
                continue
            if history_top is not None and top >= history_top:
                continue
            candidates.append(node)
        return candidates[0] if len(candidates) == 1 else None

    @staticmethod
    def _money_node_at_point(state: Dict[str, Any], point: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            x = int(point.get("x"))
            y = int(point.get("y"))
        except (TypeError, ValueError):
            return None
        selected = None
        selected_area = None
        for node in state.get("nodes", []):
            bounds = node.get("bounds") or {}
            try:
                inside = (
                    bounds["left"] <= x <= bounds["right"]
                    and bounds["top"] <= y <= bounds["bottom"]
                )
            except (KeyError, TypeError, ValueError):
                continue
            if not inside or not str(node.get("text") or "").strip():
                continue
            area = (bounds["right"] - bounds["left"]) * (bounds["bottom"] - bounds["top"])
            if selected is None or area < selected_area:
                selected = node
                selected_area = area
        return selected

    @staticmethod
    def _parse_money(text: str) -> Decimal:
        cleaned = re.sub(r"[,_元\s]", "", text)
        match = re.search(r"[-+]?\d+(?:\.\d+)?", cleaned)
        if not match:
            raise ValueError(f"no money amount in {text!r}")
        return Decimal(match.group(0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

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
    )

    try:
        macro_data = player.load_macro_from_folder(trajectory_folder)
        return await player.replay_macro(
            macro_data, start_from_step=start_from_step, max_steps=max_steps
        )
    except Exception as e:
        logger.error(f"❌ Error replaying macro folder {trajectory_folder}: {e}")
        return False

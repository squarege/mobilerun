"""Wait for a capability-guarded selector without guessing coordinates or dismissing UI."""

import asyncio
import logging
import math

from mobilerun.macro.matcher import compare_states
from mobilerun.macro.state import clickable_selector_target, normalize_ui_state

logger = logging.getLogger(__name__)

_POLL_INTERVAL = 0.25

# One full accessibility snapshot of the broker app's home feed is ~130 KB and
# crosses the adb tunnel; under morning load a single RPC can take well over 4 s.
# Cap each call well below the readiness window so a slow-but-successful dump is
# still usable instead of burning the whole window on repeated 4 s timeouts.
_STATE_CALL_TIMEOUT_S = 10.0

# When Portal's snapshot RPC fails or wedges, a fresh uiautomator dump over ADB
# is a valid independent observation channel. Keep enough of the readiness
# window for it after the Portal call cap.
_ADB_FALLBACK_TIMEOUT_S = 8.0
_ADB_FALLBACK_RESERVE_S = 3.0

# A single transient Portal snapshot stall (e.g. right after a cold app launch)
# can fail the whole readiness window even though the selector is present. Retry
# a bounded number of times so a momentary RPC hang does not hard-block a guarded
# tap (which is deliberately excluded from coordinate-based AI recovery).
_MAX_READINESS_RETRIES = 2
_READINESS_RETRY_BACKOFF_S = 2.0
_TRANSIENT_OBSERVATION_MARKERS = (
    "Portal observation failed",
    "Portal returned a degraded observation",
    "startup overlay still visible",
    # A stale accessibility snapshot may report the notification shade or
    # launcher while the real screen is already the broker splash. Re-check
    # with a fresh window instead of hard-blocking the guarded tap.
    "target app is not ready",
)

# Bring the target app back to the foreground when observations persistently
# disagree on the foreground package. Relaunching an existing task is
# idempotent and does not touch business state.
_APP_POKE_DELAY_S = 1.0
_APP_POKE_INTERVAL_S = 8.0


def _adb_state_fallback(driver):
    # `uiautomator dump` registers Android's UiAutomation, which unbinds the
    # Portal accessibility service and kills its socket server. In Portal-
    # required runs that turns a slow snapshot into a dead observation channel
    # (and makes the following retries fail too). Keep the ADB fallback only
    # for drivers whose Portal is optional.
    portal_required = getattr(driver, "_portal_required", None)
    if callable(portal_required) and portal_required():
        return None
    fallback = getattr(driver, "_get_ui_tree_adb", None)
    if callable(fallback):
        return fallback
    fallback = getattr(driver, "get_ui_tree", None)
    return fallback if callable(fallback) else None


async def _observe_via_adb(fallback, remaining_s):
    try:
        raw = await asyncio.wait_for(
            fallback(), min(max(remaining_s, 0.1), _ADB_FALLBACK_TIMEOUT_S)
        )
    except Exception as exc:
        return None, type(exc).__name__
    if not isinstance(raw, dict) or raw.get("error") or "a11y_tree" not in raw:
        return None, "invalid state"
    return raw, ""


async def _poke_target_app(driver, package):
    device = getattr(driver, "device", None)
    shell = getattr(device, "shell", None) if device is not None else None
    if not callable(shell):
        return False
    try:
        await asyncio.wait_for(shell(f"monkey -p {package} 1"), timeout=5.0)
        logger.warning("Target app not in foreground; relaunched %s", package)
        return True
    except Exception as exc:
        logger.debug("Target app relaunch failed: %s", exc)
        return False


async def _recover_portal(driver):
    if getattr(driver, "device", None) is None:
        return
    try:
        from mobilerun.tools.ui.provider import recover_portal_observation

        await recover_portal_observation(driver)
        logger.warning("Portal snapshot failed; restarted Portal accessibility/TCP service")
    except Exception as exc:
        logger.debug("Portal observation recovery failed: %s", exc)


async def wait_for_tap_target(
    driver, action, policy, state_threshold, _attempt=0, _recovered=False
):
    try:
        timeout = float(action.get("target_ready_seconds", policy.timeout))
    except (TypeError, ValueError):
        return None, "invalid readiness timeout"
    if not math.isfinite(timeout) or not 0 < timeout <= 60:
        return None, "readiness timeout must be greater than 0 and at most 60 seconds"
    portal = getattr(driver, "portal", None)
    if portal is None:
        return None, "Portal accessibility unavailable"

    adb_fallback = _adb_state_fallback(driver)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    reason = "no fresh Portal observation"
    prefer_fallback = False
    last_poke = loop.time() - _APP_POKE_INTERVAL_S + _APP_POKE_DELAY_S
    while (remaining := deadline - loop.time()) > 0:
        raw = None
        if prefer_fallback and adb_fallback is not None:
            raw, fallback_error = await _observe_via_adb(adb_fallback, remaining)
            if raw is None:
                reason = f"ADB observation failed ({fallback_error})"
                prefer_fallback = False
        if raw is None and not prefer_fallback:
            call_timeout = min(remaining, _STATE_CALL_TIMEOUT_S)
            if adb_fallback is not None and remaining > _ADB_FALLBACK_RESERVE_S + 0.5:
                call_timeout = min(call_timeout, remaining - _ADB_FALLBACK_RESERVE_S)
            try:
                raw = await asyncio.wait_for(portal.get_state(), max(0.05, call_timeout))
            except Exception as exc:
                reason = f"Portal observation failed ({type(exc).__name__})"
                recovered_now = False
                if not _recovered:
                    await _recover_portal(driver)
                    _recovered = True
                    recovered_now = True
                remaining = deadline - loop.time()
                # `_recover_portal` has just restarted the accessibility service
                # and TCP server; retry Portal on the next poll instead of
                # immediately switching to a destructive uiautomator dump.
                if adb_fallback is not None and remaining > 0 and not recovered_now:
                    raw, fallback_error = await _observe_via_adb(adb_fallback, remaining)
                    if raw is None:
                        reason = f"{reason}; ADB fallback failed ({fallback_error})"
                    else:
                        prefer_fallback = True
                        logger.warning(
                            "Portal observation failed (%s); using ADB uiautomator snapshot",
                            type(exc).__name__,
                        )
        if raw is not None:
            if raw.get("degraded"):
                reason = "Portal returned a degraded observation"
            else:
                state = normalize_ui_state(raw)
                if state["phone_state"].get("package") != policy.package:
                    reason = "target app is not ready"
                    now = loop.time()
                    if now - last_poke >= _APP_POKE_INTERVAL_S:
                        last_poke = now
                        await _poke_target_app(driver, policy.package)
                elif policy.screen_blocked(state):
                    reason = "startup overlay still visible"
                elif (expected := action.get("pre_state")) and not compare_states(
                    expected, state, state_threshold
                ).matches:
                    reason = "step precondition not met"
                else:
                    bounds, reason = clickable_selector_target(raw, action["selector"])
                    if bounds and loop.time() < deadline:
                        return (bounds["center_x"], bounds["center_y"]), ""
        await asyncio.sleep(max(0.0, min(deadline - loop.time(), _POLL_INTERVAL)))

    if (
        _attempt < _MAX_READINESS_RETRIES
        and reason
        and any(marker in reason for marker in _TRANSIENT_OBSERVATION_MARKERS)
    ):
        # The selector is likely present; Portal's snapshot may have been stale
        # or its RPC momentarily wedged. Give it a fresh window instead of
        # hard-blocking the guarded tap on a transient observation.
        await asyncio.sleep(_READINESS_RETRY_BACKOFF_S)
        return await wait_for_tap_target(
            driver,
            action,
            policy,
            state_threshold,
            _attempt=_attempt + 1,
            _recovered=_recovered,
        )
    return None, reason or "readiness timeout expired"

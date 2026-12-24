"""Wait for a capability-guarded selector without guessing coordinates or dismissing UI."""

import asyncio
import math

from mobilerun.macro.matcher import compare_states
from mobilerun.macro.state import clickable_selector_target, normalize_ui_state

_POLL_INTERVAL = 0.25

# One full accessibility snapshot of the broker app's home feed is ~130 KB and
# crosses the adb tunnel; under morning load a single RPC can take well over 4 s.
# Cap each call well below the readiness window so a slow-but-successful dump is
# still usable instead of burning the whole window on repeated 4 s timeouts.
_STATE_CALL_TIMEOUT_S = 10.0

# A single transient Portal snapshot stall (e.g. right after a cold app launch)
# can fail the whole readiness window even though the selector is present. Retry
# a bounded number of times so a momentary RPC hang does not hard-block a guarded
# tap (which is deliberately excluded from coordinate-based AI recovery).
_MAX_READINESS_RETRIES = 2
_READINESS_RETRY_BACKOFF_S = 2.0
_TRANSIENT_OBSERVATION_MARKERS = (
    "Portal observation failed",
    "Portal returned a degraded observation",
)


async def wait_for_tap_target(driver, action, policy, state_threshold, _attempt=0):
    try:
        timeout = float(action.get("target_ready_seconds", policy.timeout))
    except (TypeError, ValueError):
        return None, "invalid readiness timeout"
    if not math.isfinite(timeout) or not 0 < timeout <= 60:
        return None, "readiness timeout must be greater than 0 and at most 60 seconds"
    portal = getattr(driver, "portal", None)
    if portal is None:
        return None, "Portal accessibility unavailable"

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    reason = "no fresh Portal observation"
    while (remaining := deadline - loop.time()) > 0:
        try:
            raw = await asyncio.wait_for(portal.get_state(), min(remaining, _STATE_CALL_TIMEOUT_S))
        except Exception as exc:
            reason = f"Portal observation failed ({type(exc).__name__})"
        else:
            if raw.get("degraded"):
                reason = "Portal returned a degraded observation"
            else:
                state = normalize_ui_state(raw)
                if state["phone_state"].get("package") != policy.package:
                    reason = "target app is not ready"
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
        # The selector is likely present; Portal's snapshot RPC momentarily hung.
        # Give it a fresh window instead of hard-blocking the guarded tap.
        await asyncio.sleep(_READINESS_RETRY_BACKOFF_S)
        return await wait_for_tap_target(
            driver, action, policy, state_threshold, _attempt=_attempt + 1
        )
    return None, reason or "readiness timeout expired"

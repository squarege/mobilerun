"""Generic replay action handlers. The player owns execution order and guards."""

import asyncio
import logging
import time

from mobilerun.macro.action_spec import ActionSpec, action_name
from mobilerun.macro.assertions import assert_scoped_field

logger = logging.getLogger(__name__)

_KEYCODE_TO_BUTTON = {4: "back", 3: "home", 66: "enter"}


async def start_app(player, driver, action, current_state):
    package = action.get("package")
    activity = action.get("activity", None)
    cold_start = action.get("cold_start", True)
    if not cold_start and package:
        phone_state = (current_state or {}).get("phone_state") or {}
        current_pkg = phone_state.get("package") or phone_state.get("packageName")
        if not current_pkg and hasattr(player, "get_current_state_snapshot"):
            try:
                state = await player.get_current_state_snapshot()
                phone_state = (state or {}).get("phone_state") or {}
                current_pkg = phone_state.get("package") or phone_state.get("packageName")
            except Exception:
                current_pkg = None
        if current_pkg == package:
            logger.info("✅ App already in foreground (warm start): %s", package)
            return True
    logger.info("🚀 Starting app%s: %s", "" if cold_start else " (warm)", package or "(unspecified)")
    if package and getattr(driver, "device", None) is not None:
        # ``monkey`` reliably starts apps whose launcher activity
        # has an intermediate splash screen; cold starts also avoid
        # resuming a stale transaction page between workflow runs.
        if cold_start:
            await driver.device.shell(f"am force-stop {package}")
        result = await driver.device.shell(f"monkey -p {package} 1")
    else:
        result = await driver.start_app(package, activity)
    if (isinstance(result, str) and result.lower().startswith("failed")) or result is False:
        logger.error("❌ Failed to start app %s: %s", package or "(unspecified)", result)
        return False
    default_settle = 5.0 if cold_start else 2.0
    await asyncio.sleep(float(action.get("settle_seconds", default_settle)))
    return True


async def stop_app(player, driver, action, current_state):
    package = action.get("package") or player.app_package
    if not package:
        logger.error("❌ stop_app requires a package")
        return False
    logger.info("⏹️ Stopping app: %s", package)
    result = await driver.stop_app(package)
    if (isinstance(result, str) and result.lower().startswith("failed")) or result is False:
        logger.error("❌ Failed to stop app %s: %s", package, result)
        return False
    return True


async def tap(player, driver, action, current_state):
    x = action.get("x", 0)
    y = action.get("y", 0)
    logger.info(f"🫰 Tapping at ({x}, {y})")
    result = await driver.tap(x, y)
    return result is not False


async def tap_selector(player, driver, action, current_state):
    selector = action.get("selector") or {}
    state = current_state or await player.get_current_state_snapshot()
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
        logger.error("❌ Selector matched node without valid bounds: %s", selector)
        return False
    logger.info(
        "🫰 Tapping selector %s at (%s, %s)",
        selector,
        bounds["center_x"],
        bounds["center_y"],
    )
    result = await driver.tap(bounds["center_x"], bounds["center_y"])
    if result is False:
        return False
    return not action.get("opens") or await _tap_opened(player, driver, action)


async def _tap_opened(player, driver, action):
    """Wait for what the tap opens. A popup or a page still loading can swallow the tap, so it may be repeated."""

    def find(state, selector):
        return [n for n in state["nodes"] if all(n.get(k) == v for k, v in selector.items())]

    # An order may have gone through unseen, so a high-risk tap is only watched, never repeated.
    repeatable = not player._is_high_risk(action)
    deadline = time.monotonic() + float(action.get("opens_timeout", 10))
    tap_again_at = time.monotonic() + 3
    while time.monotonic() < deadline:
        state = await player.get_current_state_snapshot()
        popup = repeatable and next(
            (a for rules in player.recovery_rules if rules.applies_to(state) and (a := rules.known_action(state))),
            None,
        )
        if popup:
            logger.info("🧹 Closing a known popup: %s", popup)
            player.journal.append("popup_closed", action=popup)
            await player.action_specs[action_name(popup)].handler(player, driver, popup, state)
            await asyncio.sleep(0.5)
            tap_again_at = 0
            continue
        if find(state, action["opens"]):
            await asyncio.sleep(0.3)  # still sliding in: a tap on it now would be lost
            return True
        target = find(state, action["selector"])
        if repeatable and time.monotonic() >= tap_again_at and len(target) == 1:
            logger.info("🔁 Nothing opened, tapping %s again", action["selector"])
            await driver.tap(target[0]["bounds"]["center_x"], target[0]["bounds"]["center_y"])
            tap_again_at = time.monotonic() + 3
        await asyncio.sleep(0.2)
    seen = "、".join(str(n["text"]) for n in state["nodes"] if n.get("text"))[:300]
    player.action_error = f"点击后没有出现 {action['opens']}"
    logger.error("❌ %s; on screen: %s", player.action_error, seen)
    return False


async def swipe(player, driver, action, current_state):
    start_x = action.get("start_x", 0)
    start_y = action.get("start_y", 0)
    end_x = action.get("end_x", 0)
    end_y = action.get("end_y", 0)
    duration_ms = action.get("duration_ms", 300)

    logger.info(f"👆 Swiping from ({start_x}, {start_y}) to ({end_x}, {end_y}) in {duration_ms}ms")
    await driver.swipe(start_x, start_y, end_x, end_y, duration_ms)
    # Additional wait after swipe for UI to settle
    await asyncio.sleep(2)
    return True


async def drag(player, driver, action, current_state):
    start_x = action.get("start_x", 0)
    start_y = action.get("start_y", 0)
    end_x = action.get("end_x", 0)
    end_y = action.get("end_y", 0)
    duration = action.get("duration", action.get("duration_ms", 300) / 1000.0)

    logger.info(f"👆 Dragging from ({start_x}, {start_y}) to ({end_x}, {end_y})")
    await driver.drag(start_x, start_y, end_x, end_y, duration)
    return True


async def input_text(player, driver, action, current_state):
    return await player._replay_text_input(
        driver, action.get("text", ""), action, current_state or {}
    )


async def input_node_text(player, driver, action, current_state):
    # Deterministic copy of another visible node's text into the
    # focused/typed field (e.g. mirror the displayed limit-down
    # price into the price box). No model involvement. The source
    # node may load asynchronously (market data), so poll briefly.
    source_selector = action.get("source_selector") or {}
    deadline = time.monotonic() + float(action.get("source_wait_seconds", 10.0))
    matches = []
    while True:
        state = current_state or await player.get_current_state_snapshot()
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
    return await player._replay_text_input(
        driver, text, {**action, "clear": action.get("clear", True)}, state
    )


async def verify_nodes_text_equal(player, driver, action, current_state):
    # Exact code-side equality check between two visible nodes.
    # Unlike similarity-based post_state matching, this is binary:
    # texts must match character for character.
    source_selector = action.get("source_selector") or {}
    point = action.get("point") or {}
    state = current_state or await player.get_current_state_snapshot()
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
        area = (bounds["right"] - bounds["left"]) * (bounds["bottom"] - bounds["top"])
        # The point usually lies inside nested containers; the
        # smallest visible node containing it is the real target.
        if target_node is None or area < target_area:
            target_node = node
            target_area = area
    if target_node is None:
        logger.error("❌ verify point (%s, %s) hit no node with text", target_x, target_y)
        return False
    target_text = str(target_node.get("text") or "").strip()
    verified = source_text == target_text
    player.journal.append(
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


async def type_secret(player, driver, action, current_state):
    secret_id = action.get("secret_id")
    clear = action.get("clear", False)
    if not secret_id:
        logger.error("❌ Secret macro action is missing secret_id")
        return False

    credential_manager = player._load_credential_manager()
    if credential_manager is None:
        detail = f": {player._credential_load_error}" if player._credential_load_error else ""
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


async def key_press(player, driver, action, current_state):
    keycode = action.get("keycode", 0)
    button = _KEYCODE_TO_BUTTON.get(keycode)
    if button:
        logger.info(f"🔘 Pressing button: {button}")
        await driver.press_button(button)
    else:
        logger.warning(f"⚠️  Unknown keycode {keycode}")
        return False
    return True


async def button_press(player, driver, action, current_state):
    button = action.get("button", "")
    logger.info(f"🔘 Pressing button: {button}")
    await driver.press_button(button)
    return True


async def back(player, driver, action, current_state):
    logger.info("⬅️  Pressing back button")
    await driver.press_button("back")
    return True


async def wait(player, driver, action, current_state):
    duration = action.get("duration", 1.0)
    logger.info(f"⏳ Waiting for {duration} seconds")
    await asyncio.sleep(duration)
    return True


BUILTIN_ACTIONS = {
    "start_app": ActionSpec(start_app, recovery_fields=("package",), establishes_context=True),
    "stop_app": ActionSpec(stop_app, recovery_fields=("package",)),
    "tap": ActionSpec(
        tap,
        recovery_fields=(
            "x",
            "y",
        ),
    ),
    "tap_selector": ActionSpec(tap_selector, recovery_fields=("selector",)),
    "swipe": ActionSpec(
        swipe,
        recovery_fields=(
            "start_x",
            "start_y",
            "end_x",
            "end_y",
        ),
    ),
    "drag": ActionSpec(
        drag,
        recovery_fields=(
            "start_x",
            "start_y",
            "end_x",
            "end_y",
        ),
    ),
    "input_text": ActionSpec(input_text, recovery_fields=("text",)),
    "input_node_text": ActionSpec(input_node_text, recovery_fields=("source_selector",)),
    "verify_nodes_text_equal": ActionSpec(
        verify_nodes_text_equal,
        recovery_fields=(
            "source_selector",
            "point",
        ),
    ),
    "assert_scoped_field": ActionSpec(
        assert_scoped_field,
        recovery_fields=None,
        describe=lambda action: str(action.get("label") or action.get("intent") or ""),
    ),
    "type_secret": ActionSpec(
        type_secret, recovery_fields=("secret_id",), required_fields=("secret_id",)
    ),
    "key_press": ActionSpec(key_press, recovery_fields=("keycode",)),
    "button_press": ActionSpec(button_press, recovery_fields=("button",)),
    "back": ActionSpec(back, recovery_fields=()),
    "wait": ActionSpec(wait, recovery_fields=(), establishes_context=True),
}

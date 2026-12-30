"""Replay the startup trade-tab step against synthetic Android accessibility trees."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mobilerun.capabilities import resolve_capabilities
from mobilerun.macro.contracts import RecoveryOutcome
from mobilerun.macro.replay import MacroPlayer
from mobilerun.macro.state import MACRO_SCHEMA_VERSION

PACKAGE = "com.hexin.plat.android"
SELECTOR = {"resource_id": f"{PACKAGE}:id/title", "text": "交易"}


def tree(*, package=PACKAGE, copies=1, enabled=True, overlay=False, degraded=False):
    tabs = [
        {
            "contentDescription": "交易",
            "clickable": True,
            "enabled": enabled,
            "bounds": [535, 2203, 725, 2337],
            "children": [{**SELECTOR, "clickable": False, "enabled": True,
                          "bounds": [601, 2280, 659, 2323]}],
        }
        for _ in range(copies)
    ]
    if overlay:
        tabs.append({"text": "加载中", "bounds": [518, 2082, 614, 2130]})
    return {"phone_state": {"package": package}, "a11y_tree": tabs, "degraded": degraded}


def run_replay(frames, *, seconds, capability=True):
    driver = SimpleNamespace(
        portal=SimpleNamespace(get_state=AsyncMock(side_effect=frames)),
        tap=AsyncMock(return_value=True),
        get_ui_tree=AsyncMock(return_value=tree()),
    )
    recover = AsyncMock(side_effect=AssertionError("must not bypass guarded entry"))
    player = MacroPlayer(
        action_set=resolve_capabilities(["broker_inspection"] if capability else []),
        on_mismatch="recover", recovery_runner=recover, delay_between_actions=0,
    )
    player.driver = driver
    macro = {"macro_schema_version": MACRO_SCHEMA_VERSION, "actions": [
        {"action_type": "tap_selector", "selector": SELECTOR, "target_ready_seconds": seconds},
    ]}
    result = asyncio.run(player.replay_macro_result(macro))
    recover.assert_not_awaited()
    return result, driver


def test_trade_waits_for_unique_enabled_parent_and_clear_page():
    result, driver = run_replay([
        tree(package="android", copies=0), tree(copies=2), tree(enabled=False),
        tree(overlay=True), tree(degraded=True), tree(),
    ], seconds=4)

    assert result.success, result.failure_reason
    assert driver.portal.get_state.await_count == 6
    driver.tap.assert_awaited_once_with(630, 2270)


@pytest.mark.parametrize("blocked", [tree(overlay=True), tree(copies=2), tree(enabled=False)])
def test_unready_trade_entry_times_out_without_tap_but_allows_ai_recovery(monkeypatch, blocked):
    from mobilerun.macro import tap_readiness

    monkeypatch.setattr(tap_readiness, "_MAX_READINESS_RETRIES", 0)
    driver = SimpleNamespace(
        portal=SimpleNamespace(get_state=AsyncMock(return_value=blocked)),
        tap=AsyncMock(return_value=True),
        get_ui_tree=AsyncMock(return_value=blocked),
    )

    recover = AsyncMock(return_value=RecoveryOutcome.unrecoverable("precondition not restored"))
    player = MacroPlayer(
        action_set=resolve_capabilities(["broker_inspection"]),
        on_mismatch="recover", recovery_runner=recover, delay_between_actions=0,
    )
    player.driver = driver
    macro = {"macro_schema_version": MACRO_SCHEMA_VERSION, "actions": [
        {"action_type": "tap_selector", "selector": SELECTOR, "target_ready_seconds": 0.04},
    ]}
    result = asyncio.run(player.replay_macro_result(macro))

    assert result.status == "BLOCKED"
    driver.tap.assert_not_awaited()
    recover.assert_awaited_once()
    assert recover.await_args.kwargs["guarded_step"] is True


def test_guarded_tap_replays_through_guard_after_ai_recovery_restores_precondition(monkeypatch):
    from mobilerun.macro import tap_readiness

    monkeypatch.setattr(tap_readiness, "_MAX_READINESS_RETRIES", 0)
    ready = {"value": False}

    async def get_state():
        return tree() if ready["value"] else tree(package="android")

    async def recover(**context):
        assert context["guarded_step"] is True
        ready["value"] = True
        return RecoveryOutcome.recovered_to_same_step(reason="brought broker app forward")

    driver = SimpleNamespace(
        portal=SimpleNamespace(get_state=AsyncMock(side_effect=get_state)),
        tap=AsyncMock(return_value=True),
        get_ui_tree=AsyncMock(side_effect=lambda: tree() if ready["value"] else tree(package="android")),
    )
    recover = AsyncMock(side_effect=recover)
    player = MacroPlayer(
        action_set=resolve_capabilities(["broker_inspection"]),
        on_mismatch="recover", recovery_runner=recover, delay_between_actions=0,
    )
    player.driver = driver
    macro = {"macro_schema_version": MACRO_SCHEMA_VERSION, "actions": [
        {
            "action_type": "tap_selector",
            "selector": SELECTOR,
            "pre_state": {"phone_state": {"package": PACKAGE}},
            "target_ready_seconds": 0.04,
        },
    ]}
    result = asyncio.run(player.replay_macro_result(macro))

    assert result.success, result.failure_reason
    recover.assert_awaited_once()
    driver.tap.assert_awaited_once_with(630, 2270)


def test_guarded_recovery_cannot_claim_completion_without_passing_guard(monkeypatch):
    from mobilerun.macro import tap_readiness

    monkeypatch.setattr(tap_readiness, "_MAX_READINESS_RETRIES", 0)
    blocked = tree(package="android")
    driver = SimpleNamespace(
        portal=SimpleNamespace(get_state=AsyncMock(return_value=blocked)),
        tap=AsyncMock(return_value=True),
        get_ui_tree=AsyncMock(return_value=blocked),
    )

    async def recover(**context):
        return RecoveryOutcome.recovered_to_same_step(
            reason="done", completed_step=True
        )

    recover = AsyncMock(side_effect=recover)
    player = MacroPlayer(
        action_set=resolve_capabilities(["broker_inspection"]),
        on_mismatch="recover", recovery_runner=recover, delay_between_actions=0,
    )
    player.driver = driver
    macro = {"macro_schema_version": MACRO_SCHEMA_VERSION, "actions": [
        {
            "action_type": "tap_selector",
            "selector": SELECTOR,
            "pre_state": {"phone_state": {"package": PACKAGE}},
            "target_ready_seconds": 0.04,
        },
    ]}
    result = asyncio.run(player.replay_macro_result(macro))

    assert result.status == "BLOCKED"
    driver.tap.assert_not_awaited()


def test_slow_portal_snapshot_inside_call_cap_is_still_accepted(monkeypatch):
    # Morning load pushed a ~130 KB home-feed snapshot past the old 4 s call cap;
    # a slow-but-successful dump must be usable within the readiness window.
    from mobilerun.macro import tap_readiness

    assert tap_readiness._STATE_CALL_TIMEOUT_S >= 8.0
    monkeypatch.setattr(tap_readiness, "_STATE_CALL_TIMEOUT_S", 0.6)

    async def slow_state():
        await asyncio.sleep(0.35)
        return tree()

    driver = SimpleNamespace(
        portal=SimpleNamespace(get_state=AsyncMock(side_effect=slow_state)),
        tap=AsyncMock(return_value=True),
        get_ui_tree=AsyncMock(return_value=tree()),
    )
    player = MacroPlayer(
        action_set=resolve_capabilities(["broker_inspection"]),
        on_mismatch="recover",
        recovery_runner=AsyncMock(side_effect=AssertionError("must not bypass guarded entry")),
        delay_between_actions=0,
    )
    player.driver = driver
    macro = {"macro_schema_version": MACRO_SCHEMA_VERSION, "actions": [
        {"action_type": "tap_selector", "selector": SELECTOR, "target_ready_seconds": 3},
    ]}
    result = asyncio.run(player.replay_macro_result(macro))

    assert result.success, result.failure_reason
    driver.tap.assert_awaited_once_with(630, 2270)


def test_normal_workflow_does_not_use_broker_readiness_rules():
    result, driver = run_replay([], seconds=0.04, capability=False)

    assert result.success
    driver.portal.get_state.assert_not_awaited()
    driver.tap.assert_awaited_once_with(630, 2301)

def test_portal_snapshot_timeout_falls_back_to_adb_without_blocking(monkeypatch):
    from mobilerun.macro import tap_readiness

    monkeypatch.setattr(tap_readiness, "_ADB_FALLBACK_RESERVE_S", 0.05)
    driver = SimpleNamespace(
        portal=SimpleNamespace(get_state=AsyncMock(side_effect=TimeoutError("snapshot"))),
        tap=AsyncMock(return_value=True),
        get_ui_tree=AsyncMock(return_value=tree()),
    )
    player = MacroPlayer(
        action_set=resolve_capabilities(["broker_inspection"]),
        on_mismatch="recover",
        recovery_runner=AsyncMock(side_effect=AssertionError("must not bypass guarded entry")),
        delay_between_actions=0,
    )
    player.driver = driver
    macro = {"macro_schema_version": MACRO_SCHEMA_VERSION, "actions": [
        {"action_type": "tap_selector", "selector": SELECTOR, "target_ready_seconds": 1},
    ]}
    result = asyncio.run(player.replay_macro_result(macro))

    assert result.success, result.failure_reason
    assert driver.portal.get_state.await_count == 2
    assert driver.get_ui_tree.await_count >= 1
    driver.tap.assert_awaited_once_with(630, 2270)


def test_portal_required_retries_portal_without_destructive_uiautomator_fallback(monkeypatch):
    from mobilerun.macro import tap_readiness

    fallback = AsyncMock(side_effect=AssertionError("uiautomator kills Portal a11y"))
    monkeypatch.setattr(tap_readiness, "_observe_via_adb", fallback)
    calls = {"n": 0}

    async def get_state():
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("snapshot")
        return tree()

    driver = SimpleNamespace(
        portal=SimpleNamespace(get_state=AsyncMock(side_effect=get_state)),
        tap=AsyncMock(return_value=True),
        get_ui_tree=AsyncMock(return_value=tree()),
        _portal_required=lambda: True,
    )
    player = MacroPlayer(
        action_set=resolve_capabilities(["broker_inspection"]),
        on_mismatch="recover",
        recovery_runner=AsyncMock(side_effect=AssertionError("must not bypass guarded entry")),
        delay_between_actions=0,
    )
    player.driver = driver
    macro = {"macro_schema_version": MACRO_SCHEMA_VERSION, "actions": [
        {"action_type": "tap_selector", "selector": SELECTOR, "target_ready_seconds": 3},
    ]}
    result = asyncio.run(player.replay_macro_result(macro))

    assert result.success, result.failure_reason
    assert calls["n"] == 2
    fallback.assert_not_awaited()
    driver.tap.assert_awaited_once_with(630, 2270)


def test_portal_timeout_and_adb_failure_reports_root_cause(monkeypatch):
    from mobilerun.macro import tap_readiness

    monkeypatch.setattr(tap_readiness, "_READINESS_RETRY_BACKOFF_S", 0)
    driver = SimpleNamespace(
        portal=SimpleNamespace(get_state=AsyncMock(side_effect=TimeoutError("snapshot"))),
        tap=AsyncMock(return_value=True),
        get_ui_tree=AsyncMock(side_effect=RuntimeError("uiautomator failed")),
    )
    player = MacroPlayer(
        action_set=resolve_capabilities(["broker_inspection"]),
        on_mismatch="stop",
        delay_between_actions=0,
    )
    player.driver = driver
    macro = {"macro_schema_version": MACRO_SCHEMA_VERSION, "actions": [
        {"action_type": "tap_selector", "selector": SELECTOR, "target_ready_seconds": 0.05},
    ]}
    result = asyncio.run(player.replay_macro_result(macro))

    assert result.status == "BLOCKED"
    assert "Portal observation failed (TimeoutError)" in result.failure_reason
    assert "ADB fallback failed" in result.failure_reason
    driver.tap.assert_not_awaited()

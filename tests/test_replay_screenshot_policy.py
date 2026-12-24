"""Lightweight replay mode: skip ordinary screenshots but keep state snapshots,
observed-summary logs, evidence screenshots and divergence screenshots."""

import asyncio
import json
import logging

from mobilerun.macro.replay import MacroPlayer
from mobilerun.macro.state import MACRO_SCHEMA_VERSION


def state(text):
    return {
        "phone_state": {"package": "example.app", "activity": "Demo"},
        "nodes": [
            {
                "text": text,
                "resource_id": f"example:id/{text}",
                "bounds": {"left": 0, "top": 0, "right": 20, "bottom": 40,
                           "center_x": 10, "center_y": 20},
            }
        ],
    }


class Driver:
    platform = "android"

    def __init__(self, current):
        self.current = current
        self.actions = []
        self.screenshots = 0

    async def get_ui_tree(self):
        return self.current

    async def screenshot(self):
        self.screenshots += 1
        return b"png"

    async def tap(self, x, y):
        self.actions.append(("tap", x, y))
        return True


def make_player(tmp_path, driver, **kwargs):
    options = {
        "delay_between_actions": 0,
        "state_timeout": 0.05,
        "state_poll_interval": 0.01,
        "journal_path": str(tmp_path / "journal.jsonl"),
        "artifacts_dir": str(tmp_path / "artifacts"),
    }
    options.update(kwargs)
    player = MacroPlayer(**options)
    player.driver = driver
    return player


def events(tmp_path):
    return [
        json.loads(line)
        for line in (tmp_path / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    ]


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def test_capture_step_screenshots_false_keeps_only_evidence_screenshot_and_logs_summary(
    tmp_path,
):
    driver = Driver(state("首页"))
    player = make_player(tmp_path, driver, capture_step_screenshots=False)
    pre = {"phone_state": {"package": "example.app"}}
    macro = {
        "macro_schema_version": MACRO_SCHEMA_VERSION,
        "actions": [
            {"action_type": "tap_selector", "selector": {"text": "首页"}, "pre_state": pre},
            {"action_type": "wait", "duration": 0, "evidence_role": "cancel", "pre_state": pre},
        ],
    }
    handler = _ListHandler()
    logger = logging.getLogger("mobilerun")
    logger.addHandler(handler)
    try:
        result = asyncio.run(player.replay_macro_result(macro))
    finally:
        logger.removeHandler(handler)

    assert result.success, result.failure_reason
    records = events(tmp_path)

    ordinary_pre = next(
        e for e in records
        if e["event"] == "observation" and e["phase"] == "pre" and e["index"] == 0
    )
    assert ordinary_pre["screenshot_skipped"] is True
    assert "screenshot_path" not in ordinary_pre
    assert (tmp_path / ordinary_pre["state_path"]).is_file()
    assert ordinary_pre["observed_summary"]["package"] == "example.app"
    assert "首页" in ordinary_pre["observed_summary"]["texts"]

    ordinary_post = next(
        e for e in records
        if e["event"] == "observation" and e["phase"] == "post" and e["index"] == 0
    )
    assert ordinary_post["screenshot_skipped"] is True
    assert "screenshot_path" not in ordinary_post

    evidence_post = next(
        e for e in records
        if e["event"] == "observation" and e["phase"] == "post" and e["index"] == 1
    )
    assert evidence_post["screenshot_skipped"] is False
    assert (tmp_path / evidence_post["screenshot_path"]).is_file()
    # Only the evidence post observation hit the screenshot RPC.
    assert driver.screenshots == 1
    assert driver.actions == [("tap", 10, 20)]
    assert any(
        "观测" in message and "首页" in message and "未截图" in message
        for message in handler.messages
    )


def test_capture_step_screenshots_true_keeps_all_step_screenshots(tmp_path):
    driver = Driver(state("首页"))
    player = make_player(tmp_path, driver)
    macro = {
        "macro_schema_version": MACRO_SCHEMA_VERSION,
        "actions": [
            {"action_type": "wait", "duration": 0, "pre_state": {}},
        ],
    }
    result = asyncio.run(player.replay_macro_result(macro))

    assert result.success
    assert driver.screenshots == 2  # pre + post
    assert all(
        e.get("screenshot_skipped") is False
        for e in events(tmp_path)
        if e["event"] == "observation"
    )


def test_disabled_step_screenshots_still_capture_precondition_divergence(tmp_path):
    driver = Driver(state("首页"))
    player = make_player(
        tmp_path, driver, capture_step_screenshots=False, state_timeout=0.02
    )
    macro = {
        "macro_schema_version": MACRO_SCHEMA_VERSION,
        "actions": [
            {
                "action_type": "tap_selector",
                "selector": {"text": "首页"},
                "pre_state": {"phone_state": {"package": "other.app"}},
            },
        ],
    }
    result = asyncio.run(player.replay_macro_result(macro))

    assert not result.success
    divergence = next(e for e in events(tmp_path) if e["event"] == "divergence")
    assert (tmp_path / divergence["screenshot_path"]).is_file()
    assert driver.screenshots >= 1

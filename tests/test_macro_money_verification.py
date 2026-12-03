import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mobilerun.capabilities import resolve_capabilities
from mobilerun.capabilities.broker_inspection.actions import active_cancel_target
from mobilerun.macro.replay import MacroPlayer
from mobilerun.workflow.registry import WorkflowRegistry


def _offline_player(*, broker=True, **kwargs):
    player = MacroPlayer(action_set=resolve_capabilities(["broker_inspection"] if broker else []), **kwargs)
    player.driver = SimpleNamespace()
    return player


def _node(text, x, y):
    return {
        "text": text,
        "bounds": {"left": x - 80, "top": y - 25, "right": x + 80, "bottom": y + 25},
    }


def _state():
    return {
        "nodes": [
            _node("1,234.07", 525, 750),
            _node("0.00", 197, 750),
            _node("1,234.07", 197, 650),
        ]
    }


def _action(**overrides):
    action = {
        "action_type": "verify_money_sum",
        "label": "funds check",
        "sources": [
            {"label": "available", "x": 525, "y": 750},
            {"label": "market_value", "x": 197, "y": 750},
        ],
        "target": {"label": "total_assets", "x": 197, "y": 650},
        "tolerance": 0.01,
    }
    action.update(overrides)
    return action


def test_verify_money_sum_passes_and_journals_evidence(tmp_path):
    journal = tmp_path / "journal.jsonl"
    player = _offline_player(journal_path=str(journal))

    assert asyncio.run(player.replay_action(_action(), current_state=_state())) is True
    event = json.loads(journal.read_text().splitlines()[-1])
    assert event["event"] == "money_verification"
    assert event["calculated_value"] == 1234.07
    assert event["target_value"] == 1234.07
    assert event["difference"] == 0
    assert event["verified"] is True


@pytest.mark.parametrize("target, expected_difference, verified", [("0.29", 0.01, True), ("0.28", 0.02, False)])
def test_money_sum_uses_exact_cents_at_tolerance_boundary(tmp_path, target, expected_difference, verified):
    journal = tmp_path / "journal.jsonl"
    player = _offline_player(journal_path=str(journal))
    state = _state()
    state["nodes"][0]["text"] = "0.10"
    state["nodes"][1]["text"] = "0.20"
    state["nodes"][2]["text"] = target

    assert asyncio.run(player.replay_action(_action(), current_state=state)) is verified
    event = json.loads(journal.read_text().splitlines()[-1])
    assert event["calculated_value"] == 0.30
    assert event["difference"] == expected_difference
    assert event["verified"] is verified


def test_verify_money_sum_fails_beyond_tolerance(tmp_path):
    journal = tmp_path / "journal.jsonl"
    player = _offline_player(journal_path=str(journal))
    state = _state()
    state["nodes"][2] = _node("1,300.00", 197, 650)

    assert asyncio.run(player.replay_action(_action(), current_state=state)) is False
    event = json.loads(journal.read_text().splitlines()[-1])
    assert event["difference"] == pytest.approx(-65.93)
    assert event["verified"] is False


def test_verify_money_sum_can_record_mismatch_without_stopping(tmp_path):
    journal = tmp_path / "journal.jsonl"
    player = _offline_player(journal_path=str(journal))
    state = _state()
    state["nodes"][2] = _node("1,300.00", 197, 650)

    action = _action(continue_on_mismatch=True)
    assert asyncio.run(player.replay_action(action, current_state=state)) is True
    event = json.loads(journal.read_text().splitlines()[-1])
    assert event["verified"] is False


@pytest.mark.parametrize("obstruction", ["wrong_page", "wrong_cell", "unloaded_cell"])
def test_guarded_funds_check_rejoins_after_page_and_cells_are_ready(tmp_path, obstruction):
    package = "example.app"
    titles = [{"resource_id": "example:id/holdings_heading", "text": "Holdings"}]
    titles.extend({"resource_id": "example:id/funds_title", "text": text}
                  for text in ("Assets", "Market value", "Available"))
    phone = {"package": package}
    good = _state()
    good["phone_state"] = phone
    for node in good["nodes"]:
        node["resource_id"] = "example:id/funds_amount"
    good["nodes"].extend(titles)
    bad = {"phone_state": phone, "nodes": [dict(node) for node in good["nodes"]]}
    if obstruction == "wrong_page":
        bad["nodes"] = bad["nodes"][:3]
        for node in bad["nodes"]:
            node["resource_id"] = "example:id/quote"
    elif obstruction == "wrong_cell":
        bad["nodes"][0]["resource_id"] = "example:id/quote"
    else:
        bad["nodes"][0]["text"] = "--"

    action = _action(pre_state={"phone_state": phone, "nodes": titles})
    for point in action["sources"] + [action["target"]]:
        point["resource_id"] = "example:id/funds_amount"
    player = _offline_player(on_mismatch="recover", delay_between_actions=0, state_timeout=0,
                         journal_path=str(tmp_path / "journal.jsonl"))
    current = bad

    async def back(_button):
        nonlocal current
        current = good
        return True

    player.driver = SimpleNamespace(press_button=back)
    player.get_current_state_snapshot = AsyncMock(side_effect=lambda: current)
    chat = AsyncMock(side_effect=[SimpleNamespace(message=SimpleNamespace(content='{"action":"back"}'))])
    player.recovery_runner.llm = SimpleNamespace(achat=chat)
    macro = {"macro_schema_version": "2.0", "actions": [action]}
    result = asyncio.run(player.replay_macro_result(macro))

    assert result.status == "RECOVERED_AND_RESUMED", result.failure_reason
    assert result.llm_calls == 1
    events = [json.loads(line) for line in player.journal.path.read_text().splitlines()]
    assert [e["phase"] for e in events if e["event"] == "divergence"] == ["pre"]
    assert [e["verified"] for e in events if e["event"] == "money_verification"] == [True]
    assert [e["completed_step"] for e in events if e["event"] == "recovery_verified"] == [False]


def test_active_cancel_target_accepts_missing_history_boundary_when_unique():
    state = {
        "nodes": [
            {"text": "状态", "bounds": {"top": 376, "bottom": 481}},
            {"text": "已申报(ETF基金)", "bounds": {"top": 562, "bottom": 620}},
            {"text": "撤买", "resource_id": "com.hexin.plat.android:id/che_buy_tv", "bounds": {"top": 643, "bottom": 758}},
        ]
    }
    action = {
        "history_header_text": "其他",
        "allow_missing_history_boundary": True,
        "cancel_target_text": "撤买",
    }
    target = active_cancel_target(state, action)
    assert target is not None
    assert target["text"] == "撤买"


def test_workflow_accepts_money_sum_action(tmp_path):
    source = tmp_path / "macro.json"
    source.write_text(
        json.dumps(
            {
                "macro_schema_version": "2.0",
                "version": "2.0",
                "actions": [
                    {
                        "action_type": "verify_money_sum",
                        "sources": [{"label": "available", "x": 1, "y": 2}],
                        "target": {"label": "total", "x": 3, "y": 4},
                        "pre_state": {"nodes": []},
                    }
                ],
            }
        )
    )
    registry = WorkflowRegistry(tmp_path / "workflows")
    registry.import_macro(source, workflow_id="audit", capabilities=["broker_inspection"])
    report = registry.validate("audit", version=1)
    assert report.valid


def test_active_cancel_target_only_selects_unique_current_order():
    state = {
        "nodes": [
            {"text": "状态", "bounds": {"top": 376, "bottom": 481}},
            {"text": "买入全部撤单", "bounds": {"top": 500, "bottom": 600}},
            {"text": "其他", "bounds": {"top": 700, "bottom": 800}},
            {"text": "买入全部撤单", "bounds": {"top": 900, "bottom": 1000}},
        ]
    }
    action = {"history_header_text": "其他"}
    target = active_cancel_target(state, action)
    assert target is not None
    assert target["bounds"]["top"] == 500

    state["nodes"].append({"text": "买入全部撤单", "bounds": {"top": 550, "bottom": 650}})
    assert active_cancel_target(state, action) is None


def test_workflow_requires_cancellation_scope(tmp_path):
    source = tmp_path / "macro.json"
    source.write_text(
        json.dumps(
            {
                "macro_schema_version": "2.0",
                "version": "2.0",
                "actions": [{"action_type": "cancel_active_order", "pre_state": {"nodes": []}}],
            }
        )
    )
    registry = WorkflowRegistry(tmp_path / "workflows")
    registry.import_macro(source, workflow_id="cancel", capabilities=["broker_inspection"])
    report = registry.validate("cancel", version=1)
    assert not report.valid
    assert any("history_header_text" in error for error in report.errors)


def test_verify_order_status_journals_phase_and_matches_visible_text(tmp_path):
    journal = tmp_path / "journal.jsonl"
    player = _offline_player(journal_path=str(journal))
    state = {"nodes": [{"text": "买入 已申报（股票）", "bounds": {}}]}
    action = {
        "action_type": "verify_order_status",
        "label": "pending delegate",
        "phase": "pending",
        "status_texts": ["买入 已申报（股票）", "买入 未报"],
    }

    assert asyncio.run(player.replay_action(action, current_state=state)) is True
    event = json.loads(journal.read_text().splitlines()[-1])
    assert event["event"] == "order_status_verification"
    assert event["phase"] == "pending"
    assert event["verified"] is True


def test_verify_order_status_allows_parenthetical_wildcard_but_rejects_partial_status(tmp_path):
    journal = tmp_path / "journal.jsonl"
    player = _offline_player(journal_path=str(journal))
    action = {
        "action_type": "verify_order_status",
        "phase": "cancelled",
        "status_texts": "全部撤单(*)",
    }

    assert asyncio.run(player.replay_action(action, current_state={"nodes": [{"text": "全部撤单（基金）"}]})) is True
    event = json.loads(journal.read_text().splitlines()[-1])
    assert event["observed_statuses"] == ["全部撤单（基金）"]

    assert asyncio.run(player.replay_action(action, current_state={"nodes": [{"text": "部分撤单（基金）"}]})) is False
    event = json.loads(journal.read_text().splitlines()[-1])
    assert event["verified"] is False
    assert event["observed_candidates"] == ["部分撤单（基金）"]


def test_verify_order_status_does_not_use_unrelated_order_status(tmp_path):
    journal = tmp_path / "journal.jsonl"
    player = _offline_player(journal_path=str(journal))
    action = {
        "action_type": "verify_order_status",
        "phase": "pending",
        "status_texts": "已申报(*)",
        "target_texts": "目标 ETF",
    }
    state = {
        "nodes": [
            {"text": "其他 ETF", "bounds": {"top": 500, "bottom": 560}},
            {"text": "已申报(其他基金)", "bounds": {"top": 560, "bottom": 620}},
        ]
    }

    assert asyncio.run(player.replay_action(action, current_state=state)) is False
    event = json.loads(journal.read_text().splitlines()[-1])
    assert event["target_found"] is False
    assert event["observed_statuses"] == []


def test_verify_nodes_text_equal_journals_price_mismatch(tmp_path):
    journal = tmp_path / "journal.jsonl"
    player = _offline_player(broker=False, journal_path=str(journal))
    action = {
        "action_type": "verify_nodes_text_equal",
        "label": "verify_limit_down_price",
        "source_selector": {"resource_id": "limit_down"},
        "point": {"x": 471, "y": 638},
    }
    state = {
        "nodes": [
            {"text": "0.303", "resource_id": "limit_down", "bounds": {"left": 200, "top": 700, "right": 300, "bottom": 750}},
            {"text": "0.338", "resource_id": "", "bounds": {"left": 336, "top": 586, "right": 607, "bottom": 691}},
        ]
    }

    assert asyncio.run(player.replay_action(action, current_state=state)) is False
    event = json.loads(journal.read_text().splitlines()[-1])
    assert event["event"] == "node_text_verification"
    assert event["verified"] is False
    assert event["source_text"] == "0.303"
    assert event["target_text"] == "0.338"


def test_ensure_broker_session_scrolls_to_offscreen_broker(tmp_path):
    class FakeDriver:
        def __init__(self):
            self.swipes = []
            self.taps = []

        async def tap(self, x, y):
            self.taps.append((x, y))
            return True

        async def swipe(self, start_x, start_y, end_x, end_y, duration_ms):
            self.swipes.append((start_x, start_y, end_x, end_y, duration_ms))
            return True

    account_state = {
        "nodes": [
            {"resource_id": "com.hexin.plat.android:id/account_info_view", "bounds": {"center_x": 500, "center_y": 200}}
        ]
    }
    first_list_state = {
        "nodes": [
            {"resource_id": "com.hexin.plat.android:id/recyclerView", "bounds": {"left": 0, "top": 300, "right": 1080, "bottom": 2200}},
            {"resource_id": "com.hexin.plat.android:id/txt_qsname", "text": "其他券商", "bounds": {"center_x": 500, "center_y": 700}},
        ]
    }
    second_list_state = {
        "nodes": [
            {"resource_id": "com.hexin.plat.android:id/recyclerView", "bounds": {"left": 0, "top": 300, "right": 1080, "bottom": 2200}},
            {"resource_id": "com.hexin.plat.android:id/txt_qsname", "text": "目标券商", "bounds": {"center_x": 500, "center_y": 700}},
        ]
    }
    logged_in_state = {
        "nodes": [
            {"resource_id": "com.hexin.plat.android:id/page_title_view", "text": "目标券商", "bounds": {"center_x": 500, "center_y": 200}}
        ]
    }
    states = iter([account_state, first_list_state, second_list_state, logged_in_state])
    driver = FakeDriver()
    player = _offline_player(journal_path=str(tmp_path / "journal.jsonl"))

    async def fake_init():
        return driver

    async def fake_state():
        return next(states)

    player._initialize_driver = fake_init
    player.get_current_state_snapshot = fake_state
    action = {"broker_name": "目标券商", "max_broker_scrolls": 3, "scroll_settle_seconds": 0}

    assert asyncio.run(player.replay_action({"action_type": "ensure_broker_session", **action})) is True
    assert len(driver.swipes) == 1
    events = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text().splitlines()]
    assert any(event.get("event") == "broker_search" and event.get("found") for event in events)


def test_workflow_accepts_session_and_order_status_actions(tmp_path):
    source = tmp_path / "macro.json"
    source.write_text(
        json.dumps(
            {
                "macro_schema_version": "2.0",
                "version": "2.0",
                "actions": [
                    {
                        "action_type": "ensure_broker_session",
                        "broker_name": "{{broker_name}}",
                        "secret_id": "{{password_secret_id}}",
                        "pre_state": {"phone_state": {"package": "com.example"}},
                    },
                    {
                        "action_type": "verify_order_status",
                        "phase": "pending",
                        "status_texts": ["pending"],
                        "pre_state": {"nodes": []},
                    },
                ],
            }
        )
    )
    registry = WorkflowRegistry(tmp_path / "workflows")
    registry.import_macro(source, workflow_id="audit", capabilities=["broker_inspection"])
    report = registry.validate("audit", version=1)
    assert report.valid

"""Offline replay of a session recovery followed by deterministic navigation."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from mobilerun.capabilities import resolve_capabilities
from mobilerun.macro.recovery_agent import ScopedRecoveryAgent
from mobilerun.macro.replay import MacroPlayer

PACKAGE = "com.hexin.plat.android"
BROKER = "Example Broker"
LAYOUTS = [
    ("qs_name_text", "account_text", "menu_holdings_text"),
    ("page_title_view", "account_info_view", "btn"),
]


def node(name, text="", y=100):
    return {"resource_id": f"{PACKAGE}:id/{name}", "text": text,
            "bounds": [90, y - 10, 110, y + 10]}


@pytest.mark.parametrize("title,account,holdings", LAYOUTS)
@pytest.mark.parametrize("obstruction", [None, "wrong_broker", "account_list", "login", "ambiguous", "no_next_target"])
def test_broker_session_rejoins_as_soon_as_verified(tmp_path, title, account, holdings, obstruction):
    current = {"phone_state": {"package": PACKAGE}, "nodes": [node("other_page")]}
    new_nodes = [node(title, "Other Broker" if obstruction == "wrong_broker" else BROKER), node(account)]
    if obstruction != "no_next_target":
        new_nodes.append(node(holdings, "持仓", 200))
    if obstruction == "ambiguous":
        new_nodes.append(node(holdings, "持仓", 220))
    if obstruction == "account_list":
        new_nodes.append(node("wt_multi_data_item_qs_name", BROKER))
    if obstruction == "login":
        new_nodes.append(node("weituo_edit_trade_password"))
    taps = []
    calls = []

    class Driver:
        platform = "android"

        async def get_ui_tree(self):
            return current

        async def tap(self, x, y):
            taps.append((x, y))
            if len(taps) == 1:
                current["nodes"] = new_nodes
            return True

    class Model:
        async def achat(self, messages):
            calls.append(messages)
            if len(calls) == 1:
                action = {"action": "tap", "x": 100, "y": 300}
            else:
                action = {"action": "needs_human"}
            return SimpleNamespace(message=SimpleNamespace(content=json.dumps(action)))

    player = MacroPlayer(
        action_set=resolve_capabilities(["broker_inspection"]),
        delay_between_actions=0, on_mismatch="recover", state_timeout=0,
        journal_path=str(tmp_path / "journal.jsonl"),
    )
    player.driver = Driver()
    recovery = ScopedRecoveryAgent(player)
    recovery.llm = Model()
    player.recovery_runner = recovery
    guard = {"phone_state": {"package": PACKAGE}}
    macro = {"macro_schema_version": "2.0", "actions": [
        {"action_type": "ensure_broker_session", "broker_name": BROKER,
         "pre_state": guard, "session_ready_seconds": 0, "login_settle_polls": 1},
        {"action_type": "tap_selector", "selector": {"text": "持仓"}, "pre_state": guard},
    ]}

    result = asyncio.run(player.replay_macro_result(macro))

    if obstruction is None:
        assert result.status == "RECOVERED_AND_RESUMED"
        assert result.steps_completed == 2
        assert result.llm_calls == 1
        assert taps == [(100, 300), (100, 200)]
        records = [json.loads(line) for line in player.journal.path.read_text().splitlines()]
        assert any(e["event"] == "recovery_verified" and e["verified"] for e in records)
        assert any(e["event"] == "broker_session" and e["selected"] for e in records)
    else:
        assert not result.success
        assert result.steps_completed == 0
        assert result.llm_calls == 2
        assert taps == [(100, 300)]

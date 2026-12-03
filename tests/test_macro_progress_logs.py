"""Console progress output for guarded macro runs.

The replay and recovery loggers live under the ``mobilerun`` hierarchy so
their INFO records reach the CLI console handler; these tests pin the
step-progress, divergence, and recovery lines themselves.
"""

import asyncio
import contextlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

from mobilerun.macro.contracts import RecoveryOutcome
from mobilerun.macro.replay import MacroPlayer
from mobilerun.macro.state import MACRO_SCHEMA_VERSION

REPLAY_LOGGER = "mobilerun.macro.replay"


def _node(text, y, resource_id=""):
    return {
        "text": text,
        "resource_id": resource_id,
        "bounds": {"left": 10, "top": y, "right": 200, "bottom": y + 40,
                   "center_x": 105, "center_y": y + 20},
    }


def _player(tmp_path):
    driver = SimpleNamespace(tap=AsyncMock(return_value=True),
                             swipe=AsyncMock(return_value=True),
                             input_text=AsyncMock(return_value=True))
    player = MacroPlayer(journal_path=str(tmp_path / "journal.jsonl"),
                         delay_between_actions=0)
    player._initialize_driver = AsyncMock(return_value=driver)
    return player


@contextlib.contextmanager
def _capture(caplog, logger_name=REPLAY_LOGGER):
    logger = logging.getLogger(logger_name)
    logger.addHandler(caplog.handler)
    try:
        yield logger
    finally:
        logger.removeHandler(caplog.handler)


def test_replay_logs_step_progress(tmp_path, caplog):
    player = _player(tmp_path)
    holdings = {"nodes": [_node("持仓", 500, "com.hexin.plat.android:id/menu_holdings_text")]}
    player.get_current_state_snapshot = AsyncMock(
        side_effect=[{"nodes": []}, holdings, holdings]
    )
    macro = {
        "macro_schema_version": MACRO_SCHEMA_VERSION,
        "description": "demo",
        "actions": [
            {"action_type": "wait", "duration": 0},
            {"action_type": "tap_selector",
             "selector": {"resource_id": "com.hexin.plat.android:id/menu_holdings_text",
                          "text": "持仓"}},
        ],
    }

    with _capture(caplog):
        result = asyncio.run(player.replay_macro_result(macro))

    assert result.success
    messages = [record.getMessage() for record in caplog.records]
    assert any("▶️ Step 1/2" in message and "wait 0s" in message for message in messages)
    assert any("▶️ Step 2/2" in message and "持仓" in message for message in messages)
    assert any("✅ Step 2/2 verified" in message for message in messages)


def test_describe_action_hides_secret_values():
    described = MacroPlayer()._describe_action(
        {"action_type": "type_secret", "secret_id": "trade_pw", "text": "1-secret"}
    )
    assert described == "type_secret trade_pw"
    assert "1-secret" not in described


def test_recovery_logs_attempt_and_outcome(tmp_path, caplog):
    player = _player(tmp_path)

    async def runner(**context):
        assert "AI recovery attempt 1/1 on step 3" in caplog.text
        return RecoveryOutcome.recovered_to_same_step(
            reason="closed overlay", agent_actions=1, llm_calls=1, actions=[]
        )

    player.recovery_runner = runner

    with _capture(caplog):
        outcome = asyncio.run(player._run_recovery(
            recovery_attempts=1,
            failed_step_index=2,
            recovery_budget={"max_recoveries": 1, "max_actions": 5, "max_seconds": 180},
        ))

    assert outcome.recovered
    messages = [record.getMessage() for record in caplog.records]
    assert any("🤖 AI recovery attempt 1/1 on step 3" in message for message in messages)
    assert any("🤖 Recovery RECOVERED" in message for message in messages)


def test_recovery_logs_request_before_waiting_for_model(tmp_path, caplog):
    from mobilerun.macro.recovery_agent import ScopedRecoveryAgent

    player = _player(tmp_path)
    agent = ScopedRecoveryAgent(player)

    async def chat(**kwargs):
        assert "recovery LLM request #1 on step 3: waiting for response" in caplog.text
        assert "recovery LLM decision #1" not in caplog.text
        return SimpleNamespace(message=SimpleNamespace(content='{"action":"done"}'))

    agent.llm = SimpleNamespace(achat=chat)
    name = "mobilerun.macro.recovery_agent"
    with _capture(caplog, name), caplog.at_level(logging.INFO, logger=name):
        outcome = asyncio.run(agent(failed_step_index=2, recovery_budget={"max_actions": 1}))

    assert outcome.recovered, outcome.reason
    decision = next(r.getMessage() for r in caplog.records if "recovery LLM decision #1" in r.getMessage())
    assert "after " in decision and "s:" in decision

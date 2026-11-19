"""Recovery agent context: known-page knowledge and reasoned decisions."""

from mobilerun.macro.recovery_agent import ScopedRecoveryAgent


def test_prompt_contains_known_page_signatures():
    prompt = ScopedRecoveryAgent._prompt(
        context={"divergence": {"reason": "action failed: ensure_broker_session"},
                 "failed_step_action": {}},
        current_state={},
        actions=0,
        limit=5,
    )
    assert "BROKER SELECTION" in prompt
    assert "salse_serch" in prompt
    assert "weituo_edit_trade_password" in prompt


def test_parse_accepts_reasoned_decision_payload():
    payload = ScopedRecoveryAgent._parse_payload(
        '这是券商选择页，我按返回键退出。\n```json\n'
        '{"reason": "券商选择页", "action": "back"}\n```\n'
    )
    assert payload["action"] == "back"
    assert payload["reason"]

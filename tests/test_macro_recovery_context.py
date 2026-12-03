"""Recovery agent context: known-page knowledge and reasoned decisions."""

from mobilerun.macro.recovery_agent import ScopedRecoveryAgent


def test_parse_accepts_reasoned_decision_payload():
    payload = ScopedRecoveryAgent._parse_payload(
        '这是券商选择页，我按返回键退出。\n```json\n'
        '{"reason": "券商选择页", "action": "back"}\n```\n'
    )
    assert payload["action"] == "back"
    assert payload["reason"]

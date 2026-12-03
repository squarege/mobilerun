"""Generic recovery hands control back without asking the model to say done."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from mobilerun.macro.replay import MacroPlayer


def screen(name):
    return {
        "phone_state": {"package": "example.app"},
        "nodes": [{"resource_id": f"example:id/{name}", "text": name,
                   "bounds": [10, 10, 30, 30]}],
    }


@pytest.mark.parametrize("phase,high_risk,stale", [
    ("pre", False, False), ("action", False, False), ("post", False, False),
    ("pre", True, False), ("action", True, False), ("post", True, False),
    ("pre", False, True),
])
def test_scoped_recovery_rejoins_at_current_step(tmp_path, phase, high_risk, stale):
    start, form, unexpected, result_page = (screen(n) for n in ("start", "form", "ad", "result"))

    class Driver:
        platform = "android"
        current = start
        taps = []
        lose_after_observation = False

        async def get_ui_tree(self):
            current = self.current
            if self.lose_after_observation:
                self.lose_after_observation = False
                self.current = unexpected
            return current

        async def tap(self, x, y):
            self.taps.append((x, y))
            if (x, y) == (10, 10):
                self.current = unexpected if phase == "pre" else form
            if (x, y) == (20, 20):
                self.current = unexpected if phase in {"action", "post"} and len(self.taps) == 2 else result_page
                return phase != "action" or len(self.taps) != 2
            if (x, y) == (30, 30):
                self.current = result_page if phase == "post" else form
                self.lose_after_observation = stale
            return True

    class Model:
        calls = 0

        async def achat(self, messages):
            self.calls += 1
            # Intentionally never sends done.
            response = {"action": "tap", "x": 30, "y": 30} if self.calls == 1 else {"action": "needs_human"}
            return SimpleNamespace(message=SimpleNamespace(content=json.dumps(response)))

    player = MacroPlayer(on_mismatch="recover", state_timeout=0, delay_between_actions=0,
                         journal_path=str(tmp_path / "journal.jsonl"))
    player.driver = Driver()
    model = Model()
    player.recovery_runner.llm = model
    actions = [
        {"action_type": "tap", "x": 10, "y": 10, "pre_state": start},
        {"action_type": "tap", "x": 20, "y": 20, "pre_state": form,
         "post_state": result_page, "risk": "high" if high_risk else "low"},
        {"action_type": "tap", "x": 40, "y": 40, "pre_state": result_page},
    ]
    result = asyncio.run(player.replay_macro_result({"macro_schema_version": "2.0", "actions": actions}))

    if stale:
        assert result.status == "BLOCKED"
        assert result.steps_completed == 1
        assert player.driver.taps == [(10, 10), (30, 30)]
        assert model.calls == 1
    elif high_risk:
        assert result.status == ("BLOCKED" if phase == "pre" else "UNKNOWN_OUTCOME")
        assert model.calls == 0
        assert player.driver.taps == ([(10, 10)] if phase == "pre" else [(10, 10), (20, 20)])
    else:
        assert result.status == "RECOVERED_AND_RESUMED", result.failure_reason
        assert result.steps_completed == 3
        assert model.calls == 1
        assert result.llm_calls == 1
        expected = [(10, 10), (30, 30), (20, 20), (40, 40)]
        if phase == "action":
            expected.insert(1, (20, 20))
        if phase == "post":
            expected[1:3] = [(20, 20), (30, 30)]
        assert player.driver.taps == expected
        records = [json.loads(line) for line in player.journal.path.read_text().splitlines()]
        assert any(e["event"] == "divergence" and e["phase"] == phase for e in records)
        assert any(e["event"] == "recovery_verified" and e["verified"] for e in records)

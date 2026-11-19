"""End-to-end recovery context, execution, evidence, and learning contracts."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from mobilerun.macro.contracts import RecoveryOutcome
from mobilerun.macro.recovery_agent import ScopedRecoveryAgent
from mobilerun.macro.replay import MacroPlayer


def state(text):
    return {
        "phone_state": {"package": "example.app"},
        "nodes": [
            {
                "text": text,
                "resource_id": f"example:id/{text}",
                "bounds": {"center_x": 10, "center_y": 20},
            }
        ],
    }


class Driver:
    platform = "android"

    def __init__(self, current):
        self.current = current
        self.actions = []

    async def get_ui_tree(self):
        return self.current

    async def screenshot(self):
        return b"screenshot"

    async def tap(self, x, y):
        self.actions.append(("tap", x, y))
        return True

    async def input_text(self, text, clear=False):
        self.actions.append(("input_text", text, clear))
        return True


def player(tmp_path, current, **kwargs):
    instance = MacroPlayer(
        delay_between_actions=0,
        state_timeout=0.001,
        state_poll_interval=0,
        journal_path=str(tmp_path / "journal.jsonl"),
        artifacts_dir=str(tmp_path / "artifacts"),
        **kwargs,
    )
    instance.driver = Driver(current)
    return instance


def events(instance):
    return [json.loads(line) for line in instance.journal.path.read_text().splitlines()]


class Model:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.prompts = []

    async def achat(self, messages):
        self.prompts.append(messages[-1].content)
        return SimpleNamespace(message=SimpleNamespace(content=json.dumps(next(self.responses))))


def test_prompt_includes_goal_whole_plan_notes_history_and_lessons():
    prompt = ScopedRecoveryAgent._prompt(
        {
            "description": "Search for an order",
            "workflow_context": {"name": "Order search"},
            "workflow_steps": [{"step_index": i, "intent": f"purpose-{i}"} for i in range(8)],
            "step_notes": {"notes": "Login may expire", "recovery_notes": ["Reopen search"]},
            "recovery_history": [{"action": {"action_type": "back"}, "success": True}],
            "recovery_lessons": [{"lesson": "Dismiss help before search"}],
            "failed_step_action": {},
            "failed_step_index": 4,
        },
        state("popup"),
        1,
        20,
    )
    for expected in (
        "Search for an order",
        "purpose-0",
        "purpose-7",
        "Login may expire",
        "Reopen search",
        "recovery_history",
        "Dismiss help before search",
    ):
        assert expected in prompt


def test_recovery_can_input_and_use_coordinates_and_remembers_results(tmp_path):
    instance = player(tmp_path, state("search"))
    agent = ScopedRecoveryAgent(instance)
    model = Model(
        [
            {"action": "input_text", "text": "query", "clear": True, "reason": "Fill search"},
            {"action": "tap", "x": 10, "y": 20, "reason": "Open result"},
            {"action": "done", "reason": "Search restored"},
        ]
    )
    agent.llm = model
    result = asyncio.run(
        agent(
            current_state=state("search"),
            failed_step_index=0,
            failed_step_action={},
            recovery_budget={"max_actions": 2},
        )
    )
    assert result.recovered
    assert instance.driver.actions == [("input_text", "query", True), ("tap", 10, 20)]
    assert "Fill search" in model.prompts[1]
    assert '"success": true' in model.prompts[1]
    records = events(instance)
    assert len([e for e in records if e["event"] == "recovery_action_started"]) == 2
    for event in [e for e in records if e["event"] == "recovery_action"]:
        assert event["before_screenshot_path"] != event["screenshot_path"]
        assert (tmp_path / event["before_screenshot_path"]).exists()
        assert (tmp_path / event["screenshot_path"]).exists()


def test_recovery_artifacts_do_not_overwrite_previous_attempt(tmp_path):
    instance = player(tmp_path, state("search"))
    agent = ScopedRecoveryAgent(instance)
    agent.llm = Model([{"action": "done"}, {"action": "done"}])
    for attempt in (1, 2):
        asyncio.run(
            agent(
                current_state=state("search"),
                failed_step_index=0,
                failed_step_action={},
                recovery_attempts=attempt,
                recovery_budget={"max_actions": 1},
            )
        )
    paths = [e["screenshot_path"] for e in events(instance) if e["event"] == "recovery_prompt"]
    assert len(set(paths)) == 2


def test_completed_step_is_verified_not_executed_twice_and_learned(tmp_path):
    before, popup, after = state("search"), state("popup"), state("results")
    captured = []

    async def recover(**context):
        captured.append(context)
        instance.driver.current = after
        return RecoveryOutcome.recovered_to_same_step(
            reason="Search executed",
            agent_actions=1,
            completed_step=True,
            actions=[{"action_type": "tap", "x": 10, "y": 20}],
        )

    instance = player(
        tmp_path,
        popup,
        on_mismatch="recover",
        recovery_runner=recover,
        recovery_memory_path=str(tmp_path / "lessons.jsonl"),
    )
    macro = {
        "macro_schema_version": "2.0",
        "description": "Search orders",
        "actions": [
            {
                "action_type": "tap",
                "x": 10,
                "y": 20,
                "pre_state": before,
                "post_state": after,
                "intent": "Search orders",
                "notes": "Help may cover search",
            }
        ],
    }
    result = asyncio.run(instance.replay_macro_result(macro))
    assert result.status == "RECOVERED_AND_RESUMED"
    assert instance.driver.actions == []
    assert captured[0]["workflow_steps"][0]["intent"] == "Search orders"
    assert captured[0]["step_notes"]["notes"] == "Help may cover search"
    assert any(e["event"] == "recovery_verified" for e in events(instance))
    assert (tmp_path / "lessons.jsonl").exists()
    instance.driver.current = popup
    asyncio.run(instance.replay_macro_result(macro))
    assert captured[1]["recovery_lessons"][0]["reason"] == "Search executed"


def test_false_done_never_learns_or_executes_failed_action(tmp_path):
    before, popup = state("search"), state("popup")

    async def recover(**context):
        return RecoveryOutcome.recovered_to_same_step(
            reason="Trust me", agent_actions=1, completed_step=True
        )

    instance = player(
        tmp_path,
        popup,
        on_mismatch="recover",
        recovery_runner=recover,
        recovery_memory_path=str(tmp_path / "lessons.jsonl"),
    )
    result = asyncio.run(
        instance.replay_macro_result(
            {
                "macro_schema_version": "2.0",
                "description": "Search",
                "actions": [
                    {
                        "action_type": "tap",
                        "x": 10,
                        "y": 20,
                        "pre_state": before,
                        "post_state": state("results"),
                    }
                ],
            }
        )
    )
    assert not result.success
    assert instance.driver.actions == []
    assert not (tmp_path / "lessons.jsonl").exists()


def test_action_failure_recovery_rechecks_precondition_before_retry(tmp_path):
    expected, popup = state("search"), state("popup")
    calls = []
    instance = None

    async def recover(**context):
        instance.driver.current = popup
        return RecoveryOutcome.recovered_to_same_step(reason="Incorrectly claimed success")

    instance = player(tmp_path, expected, on_mismatch="recover", recovery_runner=recover)

    async def fail_once(action, current_state=None):
        calls.append(action)
        return False

    instance.replay_action = fail_once
    result = asyncio.run(
        instance.replay_macro_result(
            {
                "macro_schema_version": "2.0",
                "description": "Search",
                "actions": [{"action_type": "tap", "x": 10, "y": 20, "pre_state": expected}],
            }
        )
    )
    assert not result.success
    assert len(calls) == 1
    assert any(e["event"] == "recovery_verified" and not e["verified"] for e in events(instance))


def test_package_only_guard_cannot_prove_step_completed(tmp_path):
    async def recover(**context):
        return RecoveryOutcome.recovered_to_same_step(completed_step=True)

    instance = player(tmp_path, state("popup"), on_mismatch="recover", recovery_runner=recover)
    result = asyncio.run(
        instance.replay_macro_result(
            {
                "macro_schema_version": "2.0",
                "actions": [
                    {
                        "action_type": "tap",
                        "x": 10,
                        "y": 20,
                        "pre_state": state("search"),
                        "post_state": {"phone_state": {"package": "example.app"}},
                    }
                ],
            }
        )
    )
    assert not result.success
    assert instance.driver.actions == []


def test_memory_is_bound_to_action_contract_not_step_number(tmp_path):
    from mobilerun.macro.recovery_context import RecoveryMemory

    memory = RecoveryMemory(tmp_path / "lessons.jsonl")
    action = {"action_type": "tap", "selector": {"text": "Search"}}
    memory.remember(action, step_index=2, reason="Close help")
    assert len(memory.for_step(action)) == 1
    assert memory.for_step({**action, "selector": {"text": "Pay"}}) == []


def test_nested_credentials_never_enter_prompt_or_state_artifacts(tmp_path):
    secret_state = {"nodes": [{"resource_id": "password", "text": "PRIVATE_VALUE"}]}
    instance = player(tmp_path, secret_state)
    asyncio.run(instance._capture_artifacts(0, "private", secret_state))
    snapshot = (tmp_path / "artifacts/states/step-0001-private.json").read_text()
    assert "PRIVATE_VALUE" not in snapshot
    assert not (tmp_path / "artifacts/screenshots/step-0001-private.png").exists()
    prompt = ScopedRecoveryAgent._prompt(
        {
            "description": "Login",
            "failed_step_action": {
                "action_type": "type_secret",
                "secret_id": "login.password",
                "text": "PRIVATE_VALUE",
                "pre_state": secret_state,
            },
            "workflow_steps": [
                {"action": {"action_type": "type_secret", "value": "PRIVATE_VALUE"}}
            ],
        },
        secret_state,
        0,
        2,
    )
    assert "PRIVATE_VALUE" not in prompt
    assert "login.password" in prompt


def test_password_screenshot_is_masked():
    import io

    from PIL import Image

    from mobilerun.macro.recovery_context import redact_screenshot

    original = Image.new("RGB", (100, 100), "white")
    data = io.BytesIO()
    original.save(data, format="PNG")
    masked = redact_screenshot(
        data.getvalue(),
        {
            "nodes": [
                {
                    "resource_id": "password",
                    "text": "private",
                    "bounds": {"left": 10, "top": 10, "right": 30, "bottom": 30},
                }
            ]
        },
    )
    image = Image.open(io.BytesIO(masked))
    assert image.getpixel((20, 20)) == (0, 0, 0)
    assert image.getpixel((50, 50)) == (255, 255, 255)


def test_recovery_timeout_preserves_started_action_and_counters(tmp_path):
    instance = player(tmp_path, state("search"), max_recovery_seconds=0.03)
    agent = ScopedRecoveryAgent(instance)
    agent.llm = Model([{"action": "tap", "x": 10, "y": 20}])
    instance.recovery_runner = agent
    began = []

    async def delayed_action(action, current_state=None):
        began.append(action)
        await asyncio.Event().wait()

    instance.replay_action = delayed_action
    result = asyncio.run(
        instance._run_recovery(
            current_state=state("search"),
            failed_step_index=0,
            failed_step_action={},
            recovery_budget={"max_actions": 2},
        )
    )
    assert result.status == "UNKNOWN_OUTCOME"
    assert result.llm_calls == 1
    assert result.agent_actions == 1
    assert len(began) == 1
    assert any(e["event"] == "recovery_action_started" for e in events(instance))
    assert any(
        e.get("outcome") == "interrupted; execution outcome unknown" for e in events(instance)
    )


def test_recovery_has_all_replay_device_and_business_operations():
    from mobilerun.macro.recovery_agent import RECOVERY_ACTIONS
    from mobilerun.workflow.registry import _ALLOWED_ACTIONS

    assert _ALLOWED_ACTIONS <= RECOVERY_ACTIONS.keys()


def test_model_gets_feedback_when_done_does_not_match_ui(tmp_path):
    before = state("search")
    instance = player(tmp_path, state("popup"))
    agent = ScopedRecoveryAgent(instance)
    model = Model([{"action": "done"}, {"action": "needs_human", "reason": "Need help"}])
    agent.llm = model
    result = asyncio.run(
        agent(
            current_state=state("popup"),
            failed_step_index=0,
            failed_step_action={"action_type": "tap", "pre_state": before},
            recovery_budget={"max_actions": 2},
        )
    )
    assert result.status == "NEEDS_HUMAN"
    assert "executor rejected done" in model.prompts[1]


def test_recovery_report_renders_decision_and_paired_evidence(tmp_path):
    from mobilerun.workflow.report import generate_report

    instance = player(tmp_path, state("search"))
    agent = ScopedRecoveryAgent(instance)
    agent.llm = Model(
        [
            {"action": "tap", "x": 10, "y": 20, "reason": "Close <help>"},
            {"action": "done", "reason": "Search restored"},
        ]
    )
    asyncio.run(
        agent(
            current_state=state("search"),
            failed_step_index=2,
            failed_step_action={},
            recovery_budget={"max_actions": 1},
        )
    )
    report = generate_report(tmp_path, tmp_path / "report.html").read_text()
    assert "Before action" in report and "After action" in report
    assert "Close &lt;help&gt;" in report
    assert "Show recovery events only" in report
    assert '<tr data-kind="recovery"><td>3</td>' in report


def test_import_populates_step_notes_and_preserves_authored_intent(tmp_path):
    from mobilerun.workflow.registry import WorkflowRegistry

    source = tmp_path / "macro.json"
    source.write_text(
        json.dumps(
            {
                "macro_schema_version": "2.0",
                "description": "Search",
                "actions": [
                    {
                        "action_type": "wait",
                        "duration": 0,
                        "pre_state": {},
                        "intent": "Wait for search",
                        "notes": "Can load slowly",
                    }
                ],
            }
        )
    )
    registry = WorkflowRegistry(tmp_path / "workflows")
    metadata = registry.import_macro(source, workflow_id="search")
    macro = json.loads(Path(registry.inspect("search")["macro_path"]).read_text())
    assert macro["actions"][0]["intent"] == "Wait for search"
    assert macro["actions"][0]["notes"] == "Can load slowly"
    assert macro["actions"][0]["recovery_notes"] == []
    assert metadata["policy"]["max_agent_actions_per_recovery"] == 20
    assert metadata["policy"]["max_recovery_seconds"] == 300


def test_completion_checks_distinct_ui_even_when_matcher_accepts_shared_resource_ids(tmp_path):
    before = state("search")
    before["nodes"].append({"resource_id": "example:id/menu", "text": "Menu"})
    after = json.loads(json.dumps(before))
    after["nodes"][0]["text"] = "Results"
    instance = player(tmp_path, before)
    outcome = RecoveryOutcome.recovered_to_same_step(completed_step=True)
    verified, _, _ = asyncio.run(
        instance._verify_recovery_rejoin(
            outcome, {"pre_state": before, "post_state": after}, None, 0
        )
    )
    assert not verified


def test_app_actions_reject_shell_syntax():
    import pytest

    with pytest.raises(ValueError, match="package identifier"):
        ScopedRecoveryAgent._action_payload({"action": "start_app", "package": "example.app; id"})


def test_registry_feeds_verified_experience_into_next_run(tmp_path, monkeypatch):
    from mobilerun.workflow import registry as module

    source = tmp_path / "macro.json"
    before, after = state("search"), state("results")
    source.write_text(
        json.dumps(
            {
                "macro_schema_version": "2.0",
                "description": "Search orders",
                "actions": [
                    {
                        "action_type": "tap",
                        "x": 10,
                        "y": 20,
                        "pre_state": before,
                        "post_state": after,
                        "notes": "Close help first",
                    }
                ],
            }
        )
    )
    registry = module.WorkflowRegistry(tmp_path / "workflows")
    registry.import_macro(source, workflow_id="search")
    registry.activate("search", version=1)
    instances, contexts = [], []

    def make_player(**kwargs):
        kwargs.update(state_timeout=0.001, state_poll_interval=0, delay_between_actions=0)
        instance = MacroPlayer(**kwargs)
        instance.driver = Driver(state("popup"))
        instances.append(instance)
        return instance

    async def recover(**context):
        contexts.append(context)
        instances[-1].driver.current = after
        return RecoveryOutcome.recovered_to_same_step(
            reason="Closed help and completed search",
            completed_step=True,
            actions=[{"action_type": "tap", "x": 10, "y": 20}],
        )

    monkeypatch.setattr(module, "MacroPlayer", make_player)
    for _ in range(2):
        result = asyncio.run(
            registry.run("search", on_divergence="recover", recovery_runner=recover)
        )
        assert result.status == "RECOVERED_AND_RESUMED", result.failure_reason
        assert Path(result.details["report_path"]).exists()
    assert contexts[0]["workflow_context"]["id"] == "search"
    assert contexts[0]["step_notes"]["notes"] == "Close help first"
    assert not contexts[0]["recovery_lessons"]
    assert contexts[1]["recovery_lessons"][0]["reason"] == "Closed help and completed search"


def test_malformed_action_shape_is_recorded_and_model_can_correct_it(tmp_path):
    instance = player(tmp_path, state("search"))
    agent = ScopedRecoveryAgent(instance)
    agent.llm = Model([{"action": {"name": "back"}}, {"action": "done"}])
    result = asyncio.run(
        agent(
            current_state=state("search"), failed_step_action={}, recovery_budget={"max_actions": 2}
        )
    )
    assert result.recovered
    assert result.llm_calls == 2
    assert any(event["event"] == "recovery_action_rejected" for event in events(instance))
    assert not instance.driver.actions


def test_side_effect_during_recovery_requires_completion_verification(tmp_path):
    instance = player(tmp_path, state("search"))
    result = RecoveryOutcome.recovered_to_same_step(side_effect_executed=True)
    verified, _, _ = asyncio.run(
        instance._verify_recovery_rejoin(result, {"pre_state": state("search")}, None, 0)
    )
    assert not verified

"""Exercise branch authoring and replay through the existing Studio and runner interfaces."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from starlette.testclient import TestClient

from mobilerun.macro.replay import MacroPlayer
from mobilerun.studio.server import create_studio_app

PACKAGE = "com.example.branchtest"
BRANCH = {
    "action_type": "if_else",
    "condition": {
        "package": PACKAGE,
        "page_anchor": {"resource_id": "home"},
        "selector": {"text": "Continue"},
    },
    "else_step_id": "absent",
    "join_step_id": "finish",
}


@pytest.mark.parametrize(
    ("nodes", "choice", "executed"),
    [
        ([{"resource_id": "home"}, {"text": "Continue"}], "then", ["present", "finish"]),
        ([{"resource_id": "home"}], "else", ["absent", "finish"]),
        ([], None, []),
        ([{"text": "Continue"}], None, []),
        ([{"resource_id": "home"}, {"text": "Continue"}, {"text": "Continue"}], None, []),
    ],
)
def test_studio_branch_executes_only_selected_path_then_rejoins(
    tmp_path, monkeypatch, nodes, choice, executed,
):
    app = create_studio_app(tmp_path, startup_token="")
    state = {"phone_state": {"package": PACKAGE}, "nodes": nodes}
    monkeypatch.setattr(MacroPlayer, "get_current_state_snapshot", AsyncMock(return_value=state))
    monkeypatch.setattr(MacroPlayer, "_initialize_driver", AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr(MacroPlayer, "replay_action", AsyncMock(return_value=True))
    monkeypatch.setattr(MacroPlayer, "capture_interruption", AsyncMock())
    registry = app.state.control_plane.registry
    recovery = AsyncMock()
    with TestClient(app) as client:
        response = client.post("/api/workflows", json={
            "id": "branch-test",
            "steps": [
                {"step_id": step_id, "action_type": "wait", "duration": 0, "pre_state": {}}
                for step_id in ("present", "absent", "finish")
            ],
        })
        initial = response.json()
        url = "/api/workflows/branch-test/versions/1"
        response = client.post(url + "/patch", json={
            "revision": initial["revision"],
            "operations": [{"op": "insert_step", "index": 0, "action": BRANCH}],
        })
        assert response.status_code == 200, response.text
        workflow = response.json()["workflow"]
        assert workflow["branches"] == [{"index": 0, "else_index": 2, "join_index": 3}]
        assert client.post(url + "/publish", json={
            "confirm": True, "revision": workflow["revision"],
        }).status_code == 200

        result = asyncio.run(registry.run("branch-test", on_divergence="recover", recovery_runner=recovery))
        recovery.assert_not_awaited()
        assert [call.args[0]["step_id"] for call in MacroPlayer.replay_action.await_args_list] == executed
        assert result.status == ("MACRO_SUCCESS" if choice else "BLOCKED")
        journal = [json.loads(line) for line in Path(result.journal_path).read_text().splitlines()]
        decision = next(event for event in journal if event["event"] == "branch_decision")
        assert decision["taken"] == choice
        assert result.steps_completed == (3 if choice else 0)
        if choice:
            assert result.details["steps_skipped"] == 1
            assert [e["action"].get("step_id") for e in journal if e.get("status") == "SKIPPED"] == [
                "absent" if choice == "then" else "present",
            ]
        else:
            assert result.details["manual_review_required"] is True


def test_studio_branch_rejects_a_target_before_the_condition(tmp_path):
    control = create_studio_app(tmp_path, startup_token="").state.control_plane
    wf = control.create_workflow("invalid-branch", steps=[
        {"step_id": key, "action_type": "wait", "pre_state": {}}
        for key in ("earlier", "present", "finish")
    ])
    from mobilerun.workflow.control_plane import ControlPlaneError

    with pytest.raises(ControlPlaneError, match="forward"):
        control.apply_patch("invalid-branch", 1, [{
            "op": "insert_step", "index": 1, "action": {**BRANCH, "else_step_id": "earlier"},
        }], revision=wf["revision"])


@pytest.mark.parametrize("match_target", [False, True])
def test_empty_branch_runs_only_the_shared_step(tmp_path, monkeypatch, match_target):
    from mobilerun.macro.state import MACRO_SCHEMA_VERSION

    nodes = [{"resource_id": "home"}]
    if match_target:
        nodes.append({"text": "Continue"})
    observe = AsyncMock(return_value={"phone_state": {"package": PACKAGE}, "nodes": nodes})
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr(MacroPlayer, "get_current_state_snapshot", observe)
    monkeypatch.setattr(MacroPlayer, "replay_action", dispatch)
    macro = {
        "macro_schema_version": MACRO_SCHEMA_VERSION,
        "actions": [
            {**BRANCH, "else_step_id": "absent" if match_target else "finish"},
            {
                "step_id": "absent" if match_target else "present",
                "action_type": "wait",
                "pre_state": {},
            },
            {"step_id": "finish", "action_type": "wait", "pre_state": {}},
        ],
    }
    player = MacroPlayer(journal_path=str(tmp_path / "journal.jsonl"), delay_between_actions=0)
    partial = asyncio.run(player.replay_macro_result(macro, start_from_step=1))
    assert partial.status == "BLOCKED"
    observe.assert_not_awaited()
    dispatch.assert_not_awaited()

    result = asyncio.run(player.replay_macro_result(macro))
    assert result.success
    assert result.details["steps_skipped"] == 1
    assert [call.args[0]["step_id"] for call in dispatch.await_args_list] == ["finish"]

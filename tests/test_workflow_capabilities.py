"""Exercise end-to-end workflow composition without connecting to Android."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from mobilerun.macro.recovery_agent import ScopedRecoveryAgent
from mobilerun.macro.replay import MacroPlayer
from mobilerun.macro.state import MACRO_SCHEMA_VERSION, normalize_ui_state
from mobilerun.workflow.cli import workflow_cli
from mobilerun.workflow.registry import WorkflowRegistry

PACKAGE = "com.hexin.plat.android"


def node(text, y, resource_id=None):
    return {"text": text, "bounds": [90, y - 10, 110, y + 10], "resource_id": resource_id}


def screen(package, *nodes):
    return {"phone_state": {"package": package}, "nodes": nodes}


def write_macro(path, actions):
    path.write_text(
        json.dumps({"macro_schema_version": MACRO_SCHEMA_VERSION, "actions": actions}),
        encoding="utf-8",
    )
    return path


def events(result):
    return [json.loads(line) for line in Path(result.journal_path).read_text().splitlines()]


def connect_fake(monkeypatch, driver):
    async def connect(player):
        player.delay_between_actions = 0
        return driver

    monkeypatch.setattr(MacroPlayer, "_initialize_driver", connect)


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("ambiguous", [False, True])
def test_full_inspection_dispatches_the_same_actions_with_legacy_or_explicit_capability(
    tmp_path, monkeypatch, legacy, ambiguous
):
    frame = screen(
        PACKAGE,
        node("Example Broker", 40, f"{PACKAGE}:id/page_title_view"),
        node("1.00", 100),
        node("2.00", 140),
        node("3.00", 180),
        node("状态", 230),
        node("Example Asset", 290),
        node("申报", 330),
        node("撤买", 400),
        node("其他", 500),
        node("撤买", 600),
        *([node("撤买", 450)] if ambiguous else []),
    )
    final = screen(PACKAGE, node("Example Asset", 290), node("全部撤单", 330))
    current = frame
    guard = {"phone_state": {"package": PACKAGE}}

    async def get_ui_tree():
        return current

    async def cancel(x, y):
        nonlocal current
        assert (x, y) == (100, 400), "only the current row may be cancelled"
        current = final
        return True

    tap = AsyncMock(side_effect=cancel)
    connect_fake(monkeypatch, SimpleNamespace(get_ui_tree=get_ui_tree, tap=tap))
    macro = write_macro(
        tmp_path / "source.json",
        [
            {
                "action_type": "ensure_broker_session",
                "broker_name": "Example Broker",
                "pre_state": guard,
            },
            {
                "action_type": "verify_money_sum",
                "pre_state": guard,
                "sources": [{"x": 100, "y": 100}, {"x": 100, "y": 140}],
                "target": {"x": 100, "y": 180},
            },
            {
                "action_type": "verify_order_status",
                "pre_state": guard,
                "phase": "pending",
                "status_texts": ["申报"],
                "target_texts": ["Example Asset"],
                "refresh_retries": 0,
            },
            {
                "action_type": "cancel_active_order",
                "pre_state": guard,
                "history_header_text": "其他",
                "settle_seconds": 0,
            },
            {
                "action_type": "verify_order_status",
                "pre_state": guard,
                "phase": "cancelled",
                "status_texts": ["全部撤单"],
                "target_texts": ["Example Asset"],
                "refresh_retries": 0,
            },
        ],
    )
    registry = WorkflowRegistry(tmp_path / "workflows")
    workflow_id = "broker-daily-inspection" if legacy else "example-inspection"
    if legacy:
        registry.import_macro(macro, workflow_id=workflow_id)
        metadata_file = Path(registry.inspect(workflow_id)["macro_path"]).with_name("workflow.json")
        metadata = json.loads(metadata_file.read_text())
        del metadata["capabilities"]
        metadata_file.write_text(json.dumps(metadata), encoding="utf-8")
    else:
        imported = CliRunner().invoke(
            workflow_cli,
            [
                "--root",
                str(registry.root),
                "import",
                str(macro),
                "--id",
                workflow_id,
                "--capability",
                "broker_inspection",
            ],
        )
        assert imported.exit_code == 0, imported.output
        assert json.loads(imported.output)["capabilities"] == ["broker_inspection"]

    registry.activate(workflow_id, version=1)
    result = asyncio.run(registry.run(workflow_id, on_divergence="recover"))

    assert result.llm_calls == 0
    if ambiguous:
        assert result.status == "UNKNOWN_OUTCOME"
        assert result.steps_completed == 3
        tap.assert_not_awaited()
    else:
        assert result.status == "MACRO_SUCCESS", result.failure_reason
        assert result.steps_completed == 5
        tap.assert_awaited_once_with(100, 400)
    evidence = events(result)
    assert any(e["event"] == "broker_session" and e["selected"] for e in evidence)
    assert any(e["event"] == "money_verification" and e["verified"] for e in evidence)
    verified_phases = [
        e["phase"] for e in evidence if e["event"] == "order_status_verification" and e["verified"]
    ]
    assert verified_phases == (["pending"] if ambiguous else ["pending", "cancelled"])
    assert Path(result.details["report_path"]).is_file()
    assert ("capabilities" in registry.inspect(workflow_id)) is not legacy


@pytest.mark.parametrize("workflow_id,names", [("generic", None), ("broker-daily-inspection", [])])
def test_unselected_business_action_is_rejected_before_run(
    tmp_path, monkeypatch, workflow_id, names
):
    registry = WorkflowRegistry(tmp_path / "workflows")
    macro = write_macro(
        tmp_path / "source.json",
        [
            {"action_type": "wait", "duration": 0, "pre_state": {}},
            {"action_type": "ensure_broker_session", "broker_name": "Example", "pre_state": {}},
        ],
    )
    registry.import_macro(macro, workflow_id=workflow_id, capabilities=names)
    driver_init = AsyncMock(side_effect=AssertionError("must not touch Android"))
    monkeypatch.setattr(MacroPlayer, "_initialize_driver", driver_init)

    result = asyncio.run(registry.run(workflow_id, version=1, allow_draft=True))

    assert result.status == "FAILED"
    assert "ensure_broker_session" in result.failure_reason
    driver_init.assert_not_awaited()


@pytest.mark.parametrize(
    "workflow_id,package,names,app_rules",
    [
        ("generic", PACKAGE, [], False),
        ("other-app", "example.other", ["broker_inspection"], False),
        ("broker-demo", PACKAGE, ["broker_inspection"], True),
    ],
)
def test_recovery_rules_and_model_actions_are_scoped(
    tmp_path, monkeypatch, workflow_id, package, names, app_rules
):
    registry = WorkflowRegistry(tmp_path / "workflows")
    target = screen(package, node("Search", 300, f"{package}:id/search"))
    current = screen(package, node("直接登录", 70))
    model_messages = []
    backs = []

    async def get_ui_tree():
        return current

    async def press_button(button):
        nonlocal current
        backs.append(button)
        # With app-specific rules the initial back reveals a second obstruction.
        current = screen(package, node("Help", 90)) if app_rules else target

    async def achat(messages):
        nonlocal current
        model_messages.append(messages[0].content)
        # Attempting to use the business-side effect must never reach the driver.
        if len(model_messages) == 1:
            response = {"action": "cancel_active_order", "history_header_text": "Other"}
        else:
            current = target
            response = {"action": "done", "completed_step": False}
        return SimpleNamespace(message=SimpleNamespace(content=json.dumps(response)))

    tap = AsyncMock(return_value=True)
    connect_fake(
        monkeypatch, SimpleNamespace(get_ui_tree=get_ui_tree, press_button=press_button, tap=tap)
    )
    monkeypatch.setattr(ScopedRecoveryAgent, "_load_llm", lambda _: SimpleNamespace(achat=achat))
    macro = write_macro(
        tmp_path / "source.json",
        [
            {
                "action_type": "tap_selector",
                "selector": {"text": "Search"},
                "pre_state": normalize_ui_state(target),
            },
        ],
    )
    registry.import_macro(macro, workflow_id=workflow_id, capabilities=names)
    metadata_file = Path(registry.inspect(workflow_id)["macro_path"]).with_name("workflow.json")
    metadata = json.loads(metadata_file.read_text())
    metadata["policy"]["state_timeout"] = 0
    metadata_file.write_text(json.dumps(metadata), encoding="utf-8")
    registry.activate(workflow_id, version=1)
    result = asyncio.run(registry.run(workflow_id, on_divergence="recover"))

    assert result.status == "RECOVERED_AND_RESUMED", result.failure_reason
    assert result.llm_calls == 2
    assert ("BROKER SELECTION" in model_messages[0]) is app_rules
    assert ('"ensure_broker_session"' in model_messages[0]) is bool(names)
    assert '"cancel_active_order"' not in model_messages[0]
    assert backs == (["back"] if app_rules else [])
    tap.assert_awaited_once_with(100, 300)
    assert any(e["event"] == "recovery_action_rejected" for e in events(result))

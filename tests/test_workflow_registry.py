import asyncio
import json

import pytest

from mobilerun.macro.contracts import RunResult
from mobilerun.macro.replay import MacroPlayer
from mobilerun.workflow.audit_report import collect_audit_rows
from mobilerun.workflow.registry import WorkflowRegistry


def _write_macro(path):
    path.write_text(
        json.dumps(
            {
                "macro_schema_version": "2.0",
                "version": "2.0",
                "description": "Open settings",
                "actions": [
                    {
                        "action_type": "wait",
                        "duration": 0,
                        "pre_state": {"phone_state": {}, "nodes": []},
                    }
                ],
            }
        )
    )


def test_import_creates_reviewable_draft_sidecar(tmp_path):
    source = tmp_path / "macro.json"
    _write_macro(source)
    registry = WorkflowRegistry(tmp_path / "workflows")

    metadata = registry.import_macro(source, workflow_id="settings", name="Settings")

    assert metadata["status"] == "draft"
    assert metadata["version"] == 1
    stored = tmp_path / "workflows" / "settings" / "versions" / "0001"
    assert (stored / "macro.json").exists()
    assert (stored / "workflow.json").exists()


def test_validate_and_activate_require_valid_macro(tmp_path):
    source = tmp_path / "macro.json"
    _write_macro(source)
    registry = WorkflowRegistry(tmp_path / "workflows")
    registry.import_macro(source, workflow_id="settings", name="Settings")

    report = registry.validate("settings")
    assert report.valid

    activated = registry.activate("settings", version=1)
    assert activated["status"] == "active"
    assert json.loads(
        (tmp_path / "workflows" / "settings" / "active.json").read_text()
    )["version"] == 1


def test_direct_broker_run_stores_evidence_in_utc8_day_folder(tmp_path, monkeypatch):
    source = tmp_path / "macro.json"
    _write_macro(source)
    registry = WorkflowRegistry(tmp_path / "workflows")
    workflow = "broker-daily-inspection"
    registry.import_macro(source, workflow_id=workflow)
    registry.activate(workflow, version=1)

    async def fake_replay(self, macro):
        return RunResult(status="MACRO_SUCCESS")

    monkeypatch.setattr(MacroPlayer, "replay_macro_result", fake_replay)
    monkeypatch.setattr("mobilerun.workflow.registry.time.time", lambda: 1775577660)
    result = asyncio.run(registry.run(workflow, device_serial="test-device"))
    run_id = result.details["run_id"]
    assert run_id.startswith("2026-04-08_00-01-00_")
    run_dir = registry.root / workflow / "runs" / "2026-04-08" / run_id
    assert result.details["run_dir"] == str(run_dir)
    assert (run_dir / "result.json").is_file()
    assert registry.report(workflow, run_id=run_id) == run_dir / "report.html"


def test_latest_report_can_span_flat_runs_and_date_buckets(tmp_path):
    registry = WorkflowRegistry(tmp_path)
    runs = tmp_path / "inspection/runs"
    flat = runs / "2026-04-09_00-01-00_flat"
    dated = runs / "2026-04-08/2026-04-08_00-01-00_dated"
    pending = runs / "2026-04-10/2026-04-10_00-01-00_pending"
    for run_dir in (flat, dated, pending):
        run_dir.mkdir(parents=True)
    for run_dir in (flat, dated):
        (run_dir / "manifest.json").write_text(json.dumps({"run_id": run_dir.name}))
        (run_dir / "result.json").write_text(json.dumps({"run_id": run_dir.name}))
    (pending / "console.log").touch()

    assert registry.report("inspection") == flat / "report.html"
    assert [run["run_id"] for run in registry.runs("inspection")] == [dated.name, flat.name]
    rows = collect_audit_rows(tmp_path, [("inspection", None), ("inspection", dated.name)])
    assert [row["run_id"] for row in rows] == [flat.name, dated.name]


def test_parameter_substitution_is_literal_and_unknown_parameters_are_rejected():
    actions = [{"action_type": "input_text", "text": "{{query}}"}]
    rendered = WorkflowRegistry.render_actions(actions, {"query": "a+b"})

    assert rendered[0]["text"] == "a+b"
    with pytest.raises(ValueError, match="unknown workflow parameters"):
        WorkflowRegistry._resolve_params(
            {"query": {"required": True}}, {"query": "ok", "other": "x"}
        )


def test_validate_rejects_missing_pre_state(tmp_path):
    source = tmp_path / "macro.json"
    source.write_text(
        json.dumps(
            {
                "macro_schema_version": "2.0",
                "actions": [{"action_type": "tap", "x": 1, "y": 2}],
            }
        )
    )
    registry = WorkflowRegistry(tmp_path / "workflows")
    registry.import_macro(source, workflow_id="unsafe", name="Unsafe")

    report = registry.validate("unsafe")

    assert not report.valid
    assert any("pre_state" in error for error in report.errors)
    with pytest.raises(ValueError, match="validation"):
        registry.activate("unsafe", version=1)


class _FakePortal:
    def __init__(self, healthy=True):
        self.healthy = healthy
        self.pings = 0

    async def ping(self):
        self.pings += 1
        if not self.healthy:
            raise RuntimeError("portal down")
        return {"status": "success"}


class _FakeDriver:
    def __init__(self, healthy=True):
        self._connected = True
        self.portal = _FakePortal(healthy)


def _activate_workflow_with_policy(tmp_path, policy):
    source = tmp_path / "macro.json"
    _write_macro(source)
    registry = WorkflowRegistry(tmp_path / "workflows")
    registry.import_macro(source, workflow_id="light", name="Light")
    meta_path = tmp_path / "workflows" / "light" / "versions" / "0001" / "workflow.json"
    metadata = json.loads(meta_path.read_text(encoding="utf-8"))
    metadata["policy"].update(policy)
    meta_path.write_text(json.dumps(metadata), encoding="utf-8")
    registry.activate("light", version=1)
    return registry


def test_registry_reuses_healthy_driver_across_runs_and_passes_policy(tmp_path, monkeypatch):
    registry = _activate_workflow_with_policy(
        tmp_path,
        {"delay_between_actions": 0, "capture_step_screenshots": False},
    )
    shared = _FakeDriver()
    seen = []

    async def fake_replay(self, macro):
        seen.append(
            {
                "driver": self.driver,
                "delay": self.delay_between_actions,
                "screenshots": self.capture_step_screenshots,
            }
        )
        if self.driver is None:
            self.driver = _FakeDriver()
        return RunResult(status="MACRO_SUCCESS")

    monkeypatch.setattr(MacroPlayer, "replay_macro_result", fake_replay)
    box: dict = {}
    first = asyncio.run(registry.run("light", device_serial="dev", driver_box=box))
    assert first.success
    assert seen[0]["driver"] is None
    assert seen[0]["delay"] == 0.0
    assert seen[0]["screenshots"] is False
    created = box["driver"]
    assert created is not None and created is not shared

    second = asyncio.run(registry.run("light", device_serial="dev", driver_box=box))
    assert second.success
    assert seen[1]["driver"] is created
    assert created.portal.pings == 1
    assert box["driver"] is created


def test_registry_drops_unhealthy_shared_driver_and_reconnects(tmp_path, monkeypatch):
    registry = _activate_workflow_with_policy(tmp_path, {})
    stale = _FakeDriver(healthy=False)
    seen = []

    async def fake_replay(self, macro):
        seen.append(self.driver)
        if self.driver is None:
            self.driver = _FakeDriver()
        return RunResult(status="MACRO_SUCCESS")

    monkeypatch.setattr(MacroPlayer, "replay_macro_result", fake_replay)
    box = {"driver": stale}
    result = asyncio.run(registry.run("light", device_serial="dev", driver_box=box))

    assert result.success
    assert seen[0] is None
    assert stale.portal.pings == 1
    assert box["driver"] is not stale and box["driver"] is not None


def test_replay_driver_healthy_checks_connection_and_ping():
    from mobilerun.macro.replay import replay_driver_healthy

    assert asyncio.run(replay_driver_healthy(None)) is False
    disconnected = _FakeDriver()
    disconnected._connected = False
    assert asyncio.run(replay_driver_healthy(disconnected)) is False
    assert disconnected.portal.pings == 0

    healthy = _FakeDriver()
    assert asyncio.run(replay_driver_healthy(healthy)) is True
    assert healthy.portal.pings == 1

    unhealthy = _FakeDriver(healthy=False)
    assert asyncio.run(replay_driver_healthy(unhealthy)) is False

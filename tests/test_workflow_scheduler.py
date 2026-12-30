"""High-signal tests for headless scheduler, 3-stage morning broker inspection, and Studio schedule API."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import yaml
from starlette.testclient import TestClient

from mobilerun.macro.actions import start_app
from mobilerun.macro.state import MACRO_SCHEMA_VERSION
from mobilerun.studio.server import create_studio_app
from mobilerun.workflow.registry import RunResult, WorkflowRegistry
from mobilerun.workflow.scheduler import (
    ExternalNotifier,
    ScheduleRunner,
    ScheduleStore,
    _heartbeat_loop,
    compute_due_slots,
    get_timezone,
    is_calendar_match,
    save_schedules_config,
    split_broker_workflow,
)


def _write_fake_run(run_dir: Path, *, broker_name: str, status: str, events: list[dict]) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(
        json.dumps(
            {
                "run_id": run_dir.name,
                "workflow_id": "broker-morning-test",
                "parameters": {"broker_name": broker_name},
                "finished_at": 1_760_000_000.0,
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "result.json").write_text(json.dumps({"status": status}), encoding="utf-8")
    (run_dir / "journal.jsonl").write_text(
        "\n".join(json.dumps(evt, ensure_ascii=False) for evt in events) + "\n",
        encoding="utf-8",
    )
    return run_dir


def _sample_schedules_config(profiles_path: Path, notifier_script: Path, *, enabled_notify: bool = False) -> dict:
    return {
        "timezone": "Asia/Shanghai",
        "profile_path": str(profiles_path),
        "notifier": {
            "enabled": enabled_notify,
            "module_path": str(notifier_script),
            "summary_groups": ["grp-summary"],
            "alert_groups": ["grp-alert"],
            "users": ["ops@example.com"],
        },
        "schedules": [
            {
                "id": "morning-check",
                "name": "Morning Staged Inspection",
                "enabled": True,
                "kind": "staged_broker_inspection",
                "device": "dev-sim-1",
                "calendar": "cn_trading_day",
                "exclude_dates": ["2026-06-10"],
                "include_dates": ["2026-06-14"],
                "brokers": ["broker_a", "broker_b"],
                "stages": {
                    "place": {
                        "time": "08:40:00",
                        "cutoff": "09:13:30",
                        "workflow_id": "broker-morning-place",
                        "on_divergence": "recover",
                        "per_broker_timeout_s": 120,
                    },
                    "cancel": {
                        "prewarm_time": "09:14:20",
                        "time": "09:15:05",
                        "cutoff": "09:19:45",
                        "workflow_id": "broker-morning-cancel",
                        "on_divergence": "stop",
                        "per_broker_timeout_s": 30,
                        "defer_unready_once": True,
                    },
                    "verify": {
                        "time": "09:20:30",
                        "run_after_cancel": True,
                        "workflow_id": "broker-morning-verify",
                        "on_divergence": "recover",
                        "per_broker_timeout_s": 90,
                    },
                },
            }
        ],
    }


def test_calendar_and_due_slots_with_pause_allows_same_day_verify(tmp_path):
    profiles = tmp_path / "profiles.yaml"
    profiles.write_text("brokers: {}\n", encoding="utf-8")
    cfg = _sample_schedules_config(profiles, tmp_path / "push.py")
    sched = cfg["schedules"][0]

    # Weekend & CN statutory holiday closed; exclude/include overrides win.
    assert is_calendar_match(date(2026, 6, 13), sched)[0] is False  # Saturday
    assert is_calendar_match(date(2026, 10, 1), sched)[0] is False  # National Day
    assert is_calendar_match(date(2026, 6, 10), sched)[0] is False  # exclude_dates
    assert is_calendar_match(date(2026, 6, 14), sched)[0] is True   # include_dates (Sunday)
    assert is_calendar_match(date(2026, 6, 11), sched)[0] is True   # Regular trading day

    store = ScheduleStore(tmp_path / "workflows")
    tz = get_timezone("Asia/Shanghai")

    assert compute_due_slots(cfg, store, datetime(2026, 6, 11, 8, 40, 0, tzinfo=tz)) == [
        ("morning-check", "place")
    ]
    store.update_schedule_state(
        "morning-check",
        lambda e: e["completed_slots"].__setitem__("2026-06-11:place", {"status": "SUCCESS"}),
    )
    assert compute_due_slots(cfg, store, datetime(2026, 6, 11, 9, 14, 25, tzinfo=tz)) == [
        ("morning-check", "prewarm")
    ]
    store.update_schedule_state(
        "morning-check",
        lambda e: e["completed_slots"].__setitem__("2026-06-11:prewarm", {"status": "SUCCESS"}),
    )
    assert compute_due_slots(cfg, store, datetime(2026, 6, 11, 9, 15, 5, tzinfo=tz)) == [
        ("morning-check", "cancel")
    ]

    # Even if cancel paused the schedule for tomorrow, read-only verify still runs today.
    store.update_schedule_state(
        "morning-check",
        lambda e: e["completed_slots"].__setitem__("2026-06-11:cancel", {"status": "ALERT"}),
    )
    store.pause_schedule("morning-check", "unknown cancel outcome", brokers=["broker_a"])
    assert compute_due_slots(cfg, store, datetime(2026, 6, 11, 9, 17, 0, tzinfo=tz)) == [
        ("morning-check", "verify")
    ]
    # Next trading day is blocked by circuit breaker until resumed.
    assert compute_due_slots(cfg, store, datetime(2026, 6, 12, 8, 45, 0, tzinfo=tz)) == []


def test_three_stage_pipeline_skips_unplaced_defers_unready_and_merges_report(tmp_path):
    profiles = tmp_path / "profiles.yaml"
    profiles.write_text(
        yaml.safe_dump(
            {
                "brokers": {
                    "broker_a": {"broker_name": "AlphaBroker", "stock_code": "000001"},
                    "broker_b": {"broker_name": "BetaBroker", "stock_code": "000001"},
                }
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "schedules.yaml"
    save_schedules_config(cfg_path, _sample_schedules_config(profiles, tmp_path / "missing_push.py"))

    wf_root = tmp_path / "workflows"
    calls: list[tuple[str, str]] = []
    box_ids: list[tuple[str, int]] = []
    box_refs: list[dict] = []
    cancel_attempt = {"broker_a": 0}

    runner = ScheduleRunner(
        wf_root,
        config_path=cfg_path,
        preflight_fn=AsyncMock(return_value=(True, [])),
    )

    async def fake_run(workflow_id, *, device, params, on_divergence, allow_draft, timeout_s, trigger, driver_box=None):
        bid = params["broker_id"]
        bname = params["broker_name"]
        stage = trigger["stage"]
        calls.append((stage, bid))
        assert driver_box is not None
        box_refs.append(driver_box)
        box_ids.append((stage, id(driver_box)))

        if stage == "place" and bid == "broker_a":
            rdir = _write_fake_run(
                wf_root / workflow_id / "runs" / "r_place_a",
                broker_name=bname,
                status="MACRO_SUCCESS",
                events=[
                    {"event": "broker_session", "selected": True},
                    {"event": "money_verification", "label": "pre_order_funds_check", "verified": True},
                    {"event": "order_status_verification", "phase": "pending", "verified": True, "observed_statuses": ["已申报"]},
                ],
            )
            return RunResult(status="MACRO_SUCCESS", details={"run_id": "r_place_a", "run_dir": str(rdir)})

        if stage == "place" and bid == "broker_b":
            # Fails at login before any high-risk order tap -> Stage 2 must skip broker_b.
            rdir = _write_fake_run(
                wf_root / workflow_id / "runs" / "r_place_b",
                broker_name=bname,
                status="FAILED",
                events=[{"event": "broker_session", "selected": False}],
            )
            return RunResult(
                status="FAILED",
                failure_reason="session failed",
                details={"run_id": "r_place_b", "run_dir": str(rdir)},
            )

        if stage == "cancel" and bid == "broker_a":
            cancel_attempt["broker_a"] += 1
            if cancel_attempt["broker_a"] == 1:
                # Cancel button not yet visible (zero tap sent) -> must defer once safely.
                rdir = _write_fake_run(
                    wf_root / workflow_id / "runs" / "r_cancel_a_1",
                    broker_name=bname,
                    status="UNKNOWN_OUTCOME",
                    events=[{"event": "cancel_target", "found": False}],
                )
                return RunResult(
                    status="UNKNOWN_OUTCOME",
                    failure_reason="active order was not uniquely identifiable",
                    details={"run_id": "r_cancel_a_1", "run_dir": str(rdir)},
                )
            rdir = _write_fake_run(
                wf_root / workflow_id / "runs" / "r_cancel_a_2",
                broker_name=bname,
                status="MACRO_SUCCESS",
                events=[{"event": "cancel_target", "found": True}],
            )
            return RunResult(status="MACRO_SUCCESS", details={"run_id": "r_cancel_a_2", "run_dir": str(rdir)})

        if stage == "verify" and bid == "broker_a":
            rdir = _write_fake_run(
                wf_root / workflow_id / "runs" / "r_verify_a",
                broker_name=bname,
                status="MACRO_SUCCESS",
                events=[
                    {"event": "broker_session", "selected": True},
                    {"event": "order_status_verification", "phase": "cancelled", "verified": True, "observed_statuses": ["全部撤单"]},
                    {"event": "money_verification", "label": "post_cancel_funds_check", "verified": True},
                ],
            )
            return RunResult(status="MACRO_SUCCESS", details={"run_id": "r_verify_a", "run_dir": str(rdir)})

        raise AssertionError(f"Unexpected call: {stage} {bid}")

    runner._run_single_workflow = fake_run  # type: ignore[method-assign]
    tz = get_timezone("Asia/Shanghai")

    p_res = asyncio.run(
        runner.run_schedule(
            "morning-check",
            stage="place",
            enforce_cutoff=False,
            now_override=datetime(2026, 6, 11, 8, 45, 0, tzinfo=tz),
        )
    )
    assert p_res["status"] == "PARTIAL_OR_FAILED"

    c_res = asyncio.run(
        runner.run_schedule(
            "morning-check",
            stage="cancel",
            enforce_cutoff=False,
            now_override=datetime(2026, 6, 11, 9, 15, 10, tzinfo=tz),
        )
    )
    assert c_res["status"] == "SUCCESS"
    # broker_b was skipped in Stage 2; broker_a deferred once and succeeded on second attempt.
    assert [bid for st, bid in calls if st == "cancel"] == ["broker_a", "broker_a"]

    v_res = asyncio.run(
        runner.run_schedule(
            "morning-check",
            stage="verify",
            enforce_cutoff=False,
            now_override=datetime(2026, 6, 11, 9, 21, 0, tzinfo=tz),
        )
    )
    assert v_res["summary"] == {"passed": 1, "warnings": 0, "failed": 1, "unknown": 0}
    # One driver box per stage, shared by every broker attempt in that stage.
    place_boxes = {box for st, box in box_ids if st == "place"}
    cancel_boxes = {box for st, box in box_ids if st == "cancel"}
    verify_boxes = {box for st, box in box_ids if st == "verify"}
    assert len(place_boxes) == len(cancel_boxes) == len(verify_boxes) == 1
    assert place_boxes.isdisjoint(cancel_boxes) and cancel_boxes.isdisjoint(verify_boxes)
    report_json = json.loads(Path(v_res["report"]["json"]).read_text(encoding="utf-8"))
    by_broker = {row["broker"]: row for row in report_json["rows"]}
    assert by_broker["AlphaBroker"]["conclusion"] == "PASS"
    assert by_broker["AlphaBroker"]["order"] == "通过"
    assert by_broker["AlphaBroker"]["cancel"] == "通过"
    assert by_broker["BetaBroker"]["conclusion"] == "失败"
    # Abnormal summary: image still goes to the summary route (not the alert
    # route), while the text alert goes separately to the alert route.
    preview_path = (
        wf_root
        / "_schedules"
        / "batches"
        / "2026-06-11"
        / "morning-check_notify"
        / "notification_preview.json"
    )
    preview = json.loads(preview_path.read_text(encoding="utf-8"))
    image_entry, alert_entry = preview[-2], preview[-1]
    assert image_entry["alert"] is False
    assert image_entry["message"] == ""
    assert image_entry["groups"] == ["grp-summary"]
    assert image_entry["image"] and image_entry["image"].endswith(".png")
    assert alert_entry["alert"] is True
    assert alert_entry["groups"] == ["grp-alert"]
    assert alert_entry["image"] is None
    assert alert_entry["message"].startswith("🛑")


def test_place_defers_portal_snapshot_block_once_and_never_defers_after_an_order_tap(tmp_path):
    profiles = tmp_path / "profiles.yaml"
    profiles.write_text(
        yaml.safe_dump(
            {
                "brokers": {
                    "broker_a": {"broker_name": "AlphaBroker", "stock_code": "000001"},
                    "broker_b": {"broker_name": "BetaBroker", "stock_code": "000001"},
                    "broker_c": {"broker_name": "GammaBroker", "stock_code": "000001"},
                }
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    cfg = _sample_schedules_config(profiles, tmp_path / "missing_push.py")
    cfg["schedules"][0]["brokers"] = ["broker_a", "broker_b", "broker_c"]
    cfg_path = tmp_path / "schedules.yaml"
    save_schedules_config(cfg_path, cfg)

    wf_root = tmp_path / "workflows"
    calls: list[str] = []
    attempts = {"broker_a": 0}

    runner = ScheduleRunner(
        wf_root,
        config_path=cfg_path,
        preflight_fn=AsyncMock(return_value=(True, [])),
    )

    async def fake_run(workflow_id, *, device, params, on_divergence, allow_draft, timeout_s, trigger, driver_box=None):
        bid = params["broker_id"]
        bname = params["broker_name"]
        calls.append(bid)

        if bid == "broker_a":
            attempts["broker_a"] += 1
            if attempts["broker_a"] == 1:
                # Portal snapshot never returned while waiting for the 交易 tab.
                rdir = _write_fake_run(
                    wf_root / workflow_id / "runs" / "r_place_a_1",
                    broker_name=bname,
                    status="BLOCKED",
                    events=[
                        {
                            "event": "tap_readiness_blocked",
                            "selector": {"resource_id": "com.hexin.plat.android:id/title", "text": "交易"},
                            "reason": "Portal observation failed (TimeoutError)",
                        }
                    ],
                )
                return RunResult(
                    status="BLOCKED",
                    failure_reason="guarded tap target not ready or tap failed",
                    details={"run_id": "r_place_a_1", "run_dir": str(rdir)},
                )
            rdir = _write_fake_run(
                wf_root / workflow_id / "runs" / "r_place_a_2",
                broker_name=bname,
                status="MACRO_SUCCESS",
                events=[
                    {"event": "order_status_verification", "phase": "pending", "verified": True, "observed_statuses": ["已申报"]}
                ],
            )
            return RunResult(status="MACRO_SUCCESS", details={"run_id": "r_place_a_2", "run_dir": str(rdir)})

        if bid == "broker_b":
            rdir = _write_fake_run(
                wf_root / workflow_id / "runs" / "r_place_b",
                broker_name=bname,
                status="MACRO_SUCCESS",
                events=[],
            )
            return RunResult(status="MACRO_SUCCESS", details={"run_id": "r_place_b", "run_dir": str(rdir)})

        # broker_c: same readiness reason recorded, but a high-risk order tap was already
        # attempted, so retrying could double-submit.
        rdir = _write_fake_run(
            wf_root / workflow_id / "runs" / "r_place_c",
            broker_name=bname,
            status="BLOCKED",
            events=[
                {
                    "event": "tap_readiness_blocked",
                    "selector": {"resource_id": "com.hexin.plat.android:id/title", "text": "交易"},
                    "reason": "Portal observation failed (TimeoutError)",
                },
                {
                    "event": "step",
                    "step": 25,
                    "status": "STARTED",
                    "action_type": "tap_selector",
                    "action": {"risk": "high"},
                },
            ],
        )
        return RunResult(
            status="BLOCKED",
            failure_reason="guarded tap target not ready or tap failed",
            details={"run_id": "r_place_c", "run_dir": str(rdir)},
        )

    runner._run_single_workflow = fake_run  # type: ignore[method-assign]

    res = asyncio.run(
        runner.run_schedule(
            "morning-check",
            stage="place",
            enforce_cutoff=False,
            now_override=datetime(2026, 6, 11, 8, 45, 0, tzinfo=get_timezone("Asia/Shanghai")),
        )
    )

    assert res["status"] == "PARTIAL_OR_FAILED"
    # broker_a is retried once at the tail of the queue; broker_c is never retried.
    assert calls == ["broker_a", "broker_b", "broker_c", "broker_a"]
    batch = json.loads((wf_root / "_schedules" / "batches" / "2026-06-11" / "morning-check.json").read_text(encoding="utf-8"))
    assert batch["brokers"]["broker_a"]["place"]["status"] == "MACRO_SUCCESS"
    assert batch["brokers"]["broker_a"]["place"]["deferred"] is True
    assert batch["brokers"]["broker_c"]["place"]["status"] == "BLOCKED"


def test_external_notifier_respects_enabled_switch_and_dynamic_loader(tmp_path):
    calls_log = tmp_path / "calls.json"
    push_script = tmp_path / "stub_push.py"
    push_script.write_text(
        f"""
import json
from pathlib import Path
def push_msg(msg, users, group_ids):
    Path({str(calls_log)!r}).write_text(json.dumps({{"msg": msg, "users": users, "groups": group_ids}}))
def push_img(filename, filepath, users, group_ids):
    cur = json.loads(Path({str(calls_log)!r}).read_text())
    cur["img"] = filename
    Path({str(calls_log)!r}).write_text(json.dumps(cur))
""",
        encoding="utf-8",
    )
    img = tmp_path / "summary.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")

    # Disabled: must NOT import/call external script, writes preview JSON instead.
    disabled = ExternalNotifier(
        {"enabled": False, "module_path": str(push_script), "summary_groups": ["g1"], "users": []}
    )
    rec = asyncio.run(disabled.send(message="hello", image_path=img, preview_dir=tmp_path / "prev"))
    assert rec["sent"] is False
    assert not calls_log.exists()
    assert (tmp_path / "prev" / "notification_preview.json").is_file()

    # Enabled: dynamically loads and calls push_msg + push_img.
    enabled = ExternalNotifier(
        {"enabled": True, "module_path": str(push_script), "summary_groups": ["g1"], "users": ["u1"]}
    )
    rec2 = asyncio.run(enabled.send(message="done", image_path=img, preview_dir=tmp_path / "prev"))
    assert rec2["sent"] is True
    dispatched = json.loads(calls_log.read_text(encoding="utf-8"))
    assert dispatched == {"msg": "done", "users": ["u1"], "groups": ["g1"], "img": "summary.png"}


def test_split_broker_workflow_and_warm_start_app(tmp_path):
    registry = WorkflowRegistry(tmp_path / "workflows")
    macro = {
        "macro_schema_version": MACRO_SCHEMA_VERSION,
        "description": "Generic broker inspection",
        "actions": [
            {"action_type": "start_app", "package": "com.example.trade", "pre_state": {}},
            {"action_type": "ensure_broker_session", "broker_name": "{{broker_name}}", "secret_id": "{{password_secret_id}}", "pre_state": {}},
            {"action_type": "tap_selector", "selector": {"text": "持仓"}, "pre_state": {}},
            {"action_type": "verify_money_sum", "label": "pre_order_funds_check", "evidence_role": "funds_pre", "sources": [{"x": 100, "y": 100}], "target": {"x": 200, "y": 200}, "pre_state": {}},
            {"action_type": "tap_selector", "selector": {"text": "买入"}, "risk": "high", "pre_state": {}},
            {
                "action_type": "tap_selector",
                "x": 540,
                "y": 316,
                "selector": {"resource_id": "com.example.trade:id/btn", "text": "撤单"},
                "evidence_role": "order",
                "pre_state": {},
            },
            {"action_type": "verify_order_status", "phase": "pending", "status_texts": "已申报", "pre_state": {}},
            {"action_type": "cancel_active_order", "history_header_text": "其他", "risk": "high", "pre_state": {"phone_state": {"package": "com.example.trade"}}},
            {"action_type": "tap_selector", "selector": {"text": "确认撤单"}, "risk": "high", "pre_state": {}},
            {"action_type": "verify_order_status", "phase": "cancelled", "status_texts": "全部撤单", "pre_state": {}},
            {"action_type": "tap_selector", "selector": {"text": "持仓"}, "pre_state": {}},
            {"action_type": "verify_money_sum", "label": "post_cancel_funds_check", "evidence_role": "funds_post", "sources": [{"x": 100, "y": 100}], "target": {"x": 200, "y": 200}, "pre_state": {}},
            {"action_type": "stop_app", "package": "com.example.trade", "pre_state": {}},
        ],
    }
    src = tmp_path / "source.json"
    src.write_text(json.dumps(macro), encoding="utf-8")
    registry.import_macro(src, workflow_id="broker-daily-inspection", capabilities=["broker_inspection"])
    registry.activate("broker-daily-inspection", version=1)

    split = split_broker_workflow(registry, activate=True)
    assert set(split["created"].keys()) == {
        "broker-morning-place",
        "broker-morning-cancel",
        "broker-morning-verify",
    }
    cancel_macro = json.loads(
        Path(registry.inspect("broker-morning-cancel")["macro_path"]).read_text(encoding="utf-8")
    )
    assert cancel_macro["actions"][0]["cold_start"] is False
    assert cancel_macro["actions"][2]["selector"] == {"text": "撤单"}
    assert "x" not in cancel_macro["actions"][2] and "y" not in cancel_macro["actions"][2]
    assert all(a["action_type"] != "stop_app" for a in cancel_macro["actions"])
    verify_macro = json.loads(
        Path(registry.inspect("broker-morning-verify")["macro_path"]).read_text(encoding="utf-8")
    )
    assert verify_macro["actions"][2]["selector"] == {"text": "撤单"}
    assert "x" not in verify_macro["actions"][2] and "y" not in verify_macro["actions"][2]

    # Warm start_app skips am force-stop and monkey when already in foreground.
    shell = AsyncMock(return_value="ok")
    driver = SimpleNamespace(device=SimpleNamespace(shell=shell))
    ok = asyncio.run(
        start_app(
            SimpleNamespace(),
            driver,
            {"action_type": "start_app", "package": "com.example.trade", "cold_start": False},
            {"phone_state": {"package": "com.example.trade"}},
        )
    )
    assert ok is True
    shell.assert_not_awaited()


def test_studio_schedule_api_crud_and_human_gate_resume(tmp_path):
    profiles = tmp_path / "profiles.yaml"
    profiles.write_text(
        yaml.safe_dump(
            {
                "brokers": {
                    "broker_a": {
                        "broker_name": "AlphaBroker",
                        "password_secret_id": "secret_should_not_leak",
                        "stock_code": "000001",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "schedules.yaml"
    app = create_studio_app(tmp_path / "workflows", startup_token="", schedules_path=cfg_path)
    store = ScheduleStore(tmp_path / "workflows")
    store.pause_schedule("morning-check", "manual check required", brokers=["broker_a"])

    with TestClient(app) as client:
        saved = client.put(
            "/api/schedules",
            json={"config": _sample_schedules_config(profiles, tmp_path / "push.py")},
        )
        assert saved.status_code == 200
        body = saved.json()
        assert body["config"]["schedules"][0]["id"] == "morning-check"
        assert body["states"]["morning-check"]["paused_for_review"] is True
        # Broker profiles returned to UI must never expose secret IDs.
        assert body["broker_profiles"] == [
            {"id": "broker_a", "broker_name": "AlphaBroker", "stock_code": "000001"}
        ]

        # Resume requires explicit human confirmation gate.
        denied = client.post("/api/schedules/morning-check/resume", json={})
        assert denied.status_code == 403

        resumed = client.post(
            "/api/schedules/morning-check/resume",
            json={"confirm": True, "note": "checked account"},
        )
        assert resumed.status_code == 200
        assert resumed.json()["state"]["paused_for_review"] is False


def test_optional_login_stage_runs_first_and_records_failures(tmp_path):
    profiles = tmp_path / "profiles.yaml"
    profiles.write_text(
        yaml.safe_dump({"brokers": {"broker_a": {"broker_name": "A"}, "broker_b": {"broker_name": "B"}}}),
        encoding="utf-8",
    )
    raw = _sample_schedules_config(profiles, tmp_path / "push.py")
    cfg_path = tmp_path / "schedules.yaml"
    plain = save_schedules_config(cfg_path, raw)
    assert "login" not in plain["schedules"][0]["stages"]  # opt-in, old configs unchanged

    raw["schedules"][0]["stages"]["login"] = {}  # empty mapping = enabled with defaults
    cfg = save_schedules_config(cfg_path, raw)
    login = cfg["schedules"][0]["stages"]["login"]
    assert (login["workflow_id"], login["time"], login["cutoff"]) == ("broker-morning-login", "08:30:00", "08:40:00")

    tz = get_timezone("Asia/Shanghai")
    runner = ScheduleRunner(tmp_path / "workflows", config_path=cfg_path,
                            preflight_fn=AsyncMock(return_value=(True, [])))
    assert compute_due_slots(cfg, runner.store, datetime(2026, 6, 11, 8, 31, tzinfo=tz)) == [
        ("morning-check", "login")
    ]

    async def fake_run(workflow_id, *, params, trigger, **_):
        assert (workflow_id, trigger["stage"]) == ("broker-morning-login", "login")
        ok = params["broker_id"] == "broker_a"
        return RunResult(status="MACRO_SUCCESS" if ok else "FAILED", failure_reason=None if ok else "x")

    runner._run_single_workflow = fake_run  # type: ignore[method-assign]
    late = asyncio.run(runner.run_schedule("morning-check", stage="login",
                                           now_override=datetime(2026, 6, 11, 8, 31, tzinfo=tz)))
    assert late["status"] == "WINDOW_MISSED"  # real clock is past that day's 08:40 cutoff
    res = asyncio.run(runner.run_schedule("morning-check", stage="login", enforce_cutoff=False,
                                          now_override=datetime(2026, 6, 11, 8, 31, tzinfo=tz)))
    assert res["status"] == "PARTIAL_OR_FAILED" and res["alerts"] == ["B: FAILED (x)"]
    batch = runner.store.read_batch("morning-check", "2026-06-11")
    assert batch["brokers"]["broker_a"]["login"]["success"] is True
    assert compute_due_slots(cfg, runner.store, datetime(2026, 6, 11, 8, 35, tzinfo=tz)) == []


def test_preflight_failure_alerts_are_throttled_and_recovery_is_announced(tmp_path, monkeypatch):
    profiles = tmp_path / "profiles.yaml"
    profiles.write_text("brokers: {}\n", encoding="utf-8")
    cfg = _sample_schedules_config(profiles, tmp_path / "missing_push.py")
    cfg["schedules"][0]["preflight"] = {"alert_throttle_s": 300}
    cfg_path = tmp_path / "schedules.yaml"
    save_schedules_config(cfg_path, cfg)

    runner = ScheduleRunner(
        tmp_path / "workflows",
        config_path=cfg_path,
        preflight_fn=AsyncMock(
            side_effect=[
                (False, ["设备 127.0.0.1:8877 不可用: device offline"]),
                (False, ["设备 127.0.0.1:8877 不可用: device offline"]),
                (False, ["设备 127.0.0.1:8877 不可用: device unauthorized"]),
                (False, ["设备 127.0.0.1:8877 不可用: device unauthorized"]),
                (True, []),
                (True, []),
            ]
        ),
    )
    runner._exec_place_stage = AsyncMock(return_value={"status": "SUCCESS", "stage": "place"})
    sent: list[tuple[str, bool]] = []

    async def fake_send(self, *, message, image_path=None, alert=False, preview_dir=None):
        sent.append((message, alert))
        return {"sent": True}

    monkeypatch.setattr(ExternalNotifier, "send", fake_send)
    now = datetime(2026, 6, 11, 8, 40, 0, tzinfo=get_timezone("Asia/Shanghai"))

    def run_stage():
        return asyncio.run(
            runner.run_schedule(
                "morning-check", stage="place", now_override=now, enforce_cutoff=False
            )
        )

    # 1st failure alerts; 2nd identical failure 1s later is folded into the count.
    assert run_stage()["status"] == "PREFLIGHT_FAILED"
    assert run_stage()["status"] == "PREFLIGHT_FAILED"
    assert len(sent) == 1 and sent[0][1] is True
    state = runner.store.get_schedule_state("morning-check")
    rec = state["preflight_alerts"]["2026-06-11:place"]
    assert rec["failures"] == 2 and rec["suppressed"] == 1

    # A changed reason alerts immediately, while still reporting the suppressed repeats.
    assert run_stage()["status"] == "PREFLIGHT_FAILED"
    assert len(sent) == 2
    assert "device unauthorized" in sent[1][0]
    assert "已抑制 1 条重复告警" in sent[1][0]

    # Once the throttle elapses, the next repeated failure reminds again.
    runner.store.update_schedule_state(
        "morning-check",
        lambda e: e["preflight_alerts"]["2026-06-11:place"].__setitem__(
            "last_alert_at", time.time() - 301
        ),
    )
    assert run_stage()["status"] == "PREFLIGHT_FAILED"
    assert len(sent) == 3

    # Healthy preflight after the failures sends exactly one all-clear, once.
    assert run_stage()["status"] == "SUCCESS"
    assert len(sent) == 4
    recovery = sent[3][0]
    assert "已恢复" in recovery
    assert "体检失败 4 次" in recovery
    assert "已抑制 1 条重复告警" in recovery
    assert "device unauthorized" in recovery

    assert run_stage()["status"] == "SUCCESS"
    assert len(sent) == 4


def test_a_slow_push_does_not_hold_up_the_stage_after_recovery(tmp_path, monkeypatch):
    started, pushed = tmp_path / "started", tmp_path / "pushed"
    push = tmp_path / "push.py"
    push.write_text(
        "import pathlib, time\n"
        "def push_msg(message, users, groups):\n"
        "    end = time.monotonic() + 2\n"
        f"    while '已恢复' in message and time.monotonic() < end and not pathlib.Path({str(started)!r}).exists():\n"
        "        time.sleep(0.02)\n"
        f"    pathlib.Path({str(pushed)!r}).write_text(message)\n",
        encoding="utf-8",
    )
    profiles = tmp_path / "profiles.yaml"
    profiles.write_text("brokers: {}\n", encoding="utf-8")
    cfg = _sample_schedules_config(profiles, push)
    cfg["notifier"].update(enabled=True, alert_groups=["g"])
    cfg_path = tmp_path / "schedules.yaml"
    save_schedules_config(cfg_path, cfg)
    monkeypatch.setattr("mobilerun.workflow.scheduler.RECOVERY_NOTICE_MAX_S", 0.1)
    runner = ScheduleRunner(
        tmp_path / "workflows",
        config_path=cfg_path,
        preflight_fn=AsyncMock(side_effect=[(False, ["offline"]), (True, [])]),
    )
    waited_for_push = []

    async def cancel_stage(*_args, **_kwargs):
        waited_for_push.append("已恢复" in pushed.read_text())
        started.touch()
        return {"status": "SUCCESS", "stage": "cancel"}

    runner._exec_cancel_stage = cancel_stage
    now = datetime(2026, 6, 11, 9, 16, 0, tzinfo=get_timezone("Asia/Shanghai"))

    async def run_twice():
        return [
            (await runner.run_schedule("morning-check", stage="cancel", now_override=now, enforce_cutoff=False))["status"]
            for _ in range(2)
        ]

    assert asyncio.run(run_twice()) == ["PREFLIGHT_FAILED", "SUCCESS"]
    assert waited_for_push == [False]
    assert "已恢复" in pushed.read_text()  # late, but it still arrives


def test_daemon_heartbeat_keeps_updating_while_a_stage_is_running(tmp_path):
    async def scenario():
        store = ScheduleStore(tmp_path / "workflows")
        store._ensure_dirs()
        stop = asyncio.Event()
        task = asyncio.create_task(
            _heartbeat_loop(store, tmp_path / "schedules.yaml", 123.0, stop, interval_s=0.02)
        )
        try:
            await asyncio.sleep(0.03)
            first = store._read_json(store.heartbeat_path, {})["updated_at"]
            await asyncio.sleep(0.06)
            second = store._read_json(store.heartbeat_path, {})["updated_at"]
            assert second > first
            assert store.daemon_status()["running"] is True
        finally:
            stop.set()
            await task

    asyncio.run(scenario())


def test_external_notifier_times_out_instead_of_blocking_scheduler(tmp_path):
    import time as _time

    mod = tmp_path / "slow_push.py"
    mod.write_text("import time\ndef push_msg(message, users, groups):\n    time.sleep(0.5)\n")
    notifier = ExternalNotifier(
        {
            "enabled": True,
            "module_path": str(mod),
            "alert_groups": ["g"],
            "timeout_s": 0.05,
        }
    )
    async def _run():
        started = _time.monotonic()
        record = await notifier.send(message="alert", alert=True)
        return record, _time.monotonic() - started

    record, elapsed = asyncio.run(_run())

    assert record["sent"] is False
    assert "timed out" in record["error"]
    assert elapsed < 0.4

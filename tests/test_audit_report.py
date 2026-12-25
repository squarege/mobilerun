import json
from datetime import datetime

import pytest
from click.testing import CliRunner
from PIL import Image, ImageFont

from mobilerun.workflow.audit_report import (
    build_audit_row,
    build_merged_audit_row,
    generate_audit_report,
)
from mobilerun.workflow.cli import workflow_cli


def test_audit_report_formats_legacy_money_values_to_two_decimals(tmp_path):
    (tmp_path / "manifest.json").write_text(json.dumps({"workflow_id": "audit"}))
    (tmp_path / "result.json").write_text(json.dumps({"status": "MACRO_SUCCESS"}))
    event = {
        "event": "money_verification",
        "label": "post_cancel_funds_check",
        "verified": False,
        "calculated_value": 12.309999999999999,
        "target_value": 13.31,
        "difference": -1.0000000000000018,
    }
    (tmp_path / "journal.jsonl").write_text(json.dumps(event) + "\n")

    row = build_audit_row(tmp_path)
    assert row["funds"] == "警告"
    assert any("可用+总市值=12.31, 总资产=13.31, 差值=-1.00" in note for note in row["notes"])
    assert not any("999999" in note for note in row["notes"])


@pytest.fixture
def report_fonts(monkeypatch):
    # Layout tests need deterministic fonts, including on hosts without CJK fonts.
    from mobilerun.workflow import audit_image

    monkeypatch.setattr(
        audit_image, "_font", lambda size, bold=False: ImageFont.load_default(size=size)
    )


def test_audit_report_exports_png_with_summary_and_notes_only(tmp_path, report_fonts):
    row = {
        "broker": "Example Broker",
        "connectivity": "通过",
        "ksgt": "是",
        "funds": "警告",
        "order": "通过",
        "cancel": "通过",
        "conclusion": "警告",
        "notes": [
            "资金差值=-39.00；" + "备注需要完整保留。" * 80,
            "运行状态：RECOVERED_AND_RESUMED",
            "运行状态：UNKNOWN_OUTCOME",
            "副作用结果：未知，已执行高风险动作但未完成后续核验",
        ],
        "run_dir": str(tmp_path),
        "run_id": "private-run-marker",
        "evidence": {
            "order": [
                {"path": "private-account-screenshot.png", "label": "private-evidence-marker"}
            ]
        },
    }
    output = generate_audit_report([row], tmp_path / "summary.html")

    with Image.open(output.with_suffix(".png")) as picture:
        assert picture.format == "PNG"
        assert picture.width == 1440
        assert picture.height > 500
        text = picture.info["Description"]
    assert "移动端巡检" in text and "备注" in text
    assert "通过 0 / 警告 1 / 失败 0 / 未知 0" in text
    assert "巡检完成" not in text and "UTC+8" in text
    assert row["notes"][0] in text
    assert row["notes"][3] in text
    assert "运行状态" not in text
    assert "RECOVERED_AND_RESUMED" not in text
    assert "UNKNOWN_OUTCOME" not in text
    assert row["notes"][1] in output.read_text()
    assert "关键截图证据" not in text
    assert "private-" not in text


def test_audit_report_keeps_html_when_image_font_is_unavailable(tmp_path, monkeypatch):
    from mobilerun.workflow import audit_image

    def no_font(*args, **kwargs):
        raise OSError("Chinese font unavailable")

    monkeypatch.setattr(audit_image, "_font", no_font)
    (tmp_path / "empty.png").write_bytes(b"stale-image")
    output = generate_audit_report([], tmp_path / "empty.html")
    assert output.exists() and output.with_suffix(".json").exists()
    assert not output.with_suffix(".png").exists()


def test_audit_report_cli_returns_generated_image_path(tmp_path, report_fonts):
    output = tmp_path / "share.html"
    result = CliRunner().invoke(
        workflow_cli,
        [
            "--root",
            str(tmp_path / "workflows"),
            "audit-report",
            "--workflow",
            "audit",
            "--output",
            str(output),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["png"] == str(output.with_suffix(".png"))
    assert output.with_suffix(".png").is_file()
    assert payload["rows"] == []


def test_default_broker_report_uses_utc8_day_folder_and_preserves_existing_reports(
    tmp_path, monkeypatch, report_fonts
):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(1775577660, tz=tz)  # 2026-04-08 00:01 UTC+8

    monkeypatch.setattr("mobilerun.workflow.cli.datetime", FixedDatetime)
    reports = tmp_path / "broker-daily-inspection/reports"
    reports.mkdir(parents=True)
    legacy = reports / "2026-04-08.json"
    legacy.write_text("legacy export")
    args = ["--root", str(tmp_path), "audit-report", "--workflow", "broker-daily-inspection"]
    runner = CliRunner()
    for number in (2, 3):
        result = runner.invoke(workflow_cli, args)
        assert result.exit_code == 0, result.exception
        payload = json.loads(result.output)
        stem = reports / "2026-04-08" / f"2026-04-08_{number:02d}"
        for key, suffix in (("report", ".html"), ("json", ".json"), ("png", ".png")):
            path = stem.with_suffix(suffix)
            assert payload[key] == str(path)
            assert path.is_file()
    assert legacy.read_text() == "legacy export"


def test_audit_report_uses_final_session_and_only_marks_successful_recovery(tmp_path):
    (tmp_path / "manifest.json").write_text(json.dumps({"workflow_id": "audit"}))
    (tmp_path / "result.json").write_text(json.dumps({"status": "FAILED"}))
    events = [{"event": "broker_session", "selected": False}]
    for final_selected in (True, False):
        events_for_run = events + [{"event": "broker_session", "selected": final_selected}]
        (tmp_path / "journal.jsonl").write_text(
            "\n".join(json.dumps(event) for event in events_for_run) + "\n"
        )
        row = build_audit_row(tmp_path)
        assert row["connectivity"] == ("通过" if final_selected else "失败")
        assert any("会话恢复" in note for note in row["notes"]) is final_selected


def test_audit_report_maps_journal_events_to_summary(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    (run / "manifest.json").write_text(
        json.dumps(
            {
                "run_id": "r1",
                "workflow_id": "audit",
                "parameters": {"broker_name": "Example Broker"},
            }
        )
    )
    (run / "result.json").write_text(json.dumps({"status": "MACRO_SUCCESS"}))
    events = [
        {"event": "broker_session", "selected": True},
        {
            "event": "order_status_verification",
            "phase": "route",
            "verified": True,
            "observed_statuses": ["KSGT"],
        },
        {
            "event": "money_verification",
            "label": "funds",
            "verified": True,
            "calculated_value": 10,
            "target_value": 10,
            "difference": 0,
        },
        {"event": "order_status_verification", "phase": "pending", "verified": True},
        {"event": "order_status_verification", "phase": "cancelled", "verified": True},
    ]
    (run / "journal.jsonl").write_text("\n".join(json.dumps(event) for event in events) + "\n")

    row = build_audit_row(run)
    assert row["broker"] == "Example Broker"
    assert row["conclusion"] == "PASS"
    assert row["notes"] == []
    assert row["evidence"]["interruption"] == []
    output = generate_audit_report([row], tmp_path / "summary.html")
    assert output.exists()
    assert "Example Broker" in output.read_text()
    assert "无异常记录" in output.read_text()
    assert (tmp_path / "summary.json").exists()


def test_audit_report_keeps_only_abnormal_evidence(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    (run / "manifest.json").write_text(
        json.dumps(
            {
                "run_id": "r2",
                "workflow_id": "audit",
                "parameters": {"broker_name": "Example Broker"},
            }
        )
    )
    (run / "result.json").write_text(json.dumps({"status": "MACRO_SUCCESS"}))
    events = [
        {"event": "broker_session", "selected": True},
        {
            "event": "order_status_verification",
            "phase": "route",
            "verified": True,
            "observed_statuses": ["KSGT"],
        },
        {
            "event": "money_verification",
            "label": "pre",
            "verified": True,
            "calculated_value": 10,
            "target_value": 10,
            "difference": 0,
        },
        {
            "event": "money_verification",
            "label": "post",
            "verified": False,
            "calculated_value": 9,
            "target_value": 10,
            "difference": -1,
        },
        {
            "event": "order_status_verification",
            "phase": "pending",
            "verified": False,
            "observed_statuses": ["未知状态"],
        },
        {"event": "order_status_verification", "phase": "cancelled", "verified": True},
    ]
    (run / "journal.jsonl").write_text("\n".join(json.dumps(event) for event in events) + "\n")

    row = build_audit_row(run)
    assert len(row["notes"]) == 2
    assert any("post" in note and "差值=-1" in note for note in row["notes"])
    assert any("下单状态：失败" in note and "未知状态" in note for note in row["notes"])
    assert not any("pre" in note for note in row["notes"])


def test_audit_report_groups_embedded_evidence_screenshots_by_broker(tmp_path):
    run = tmp_path / "run"
    (run / "artifacts" / "screenshots").mkdir(parents=True)
    (run / "artifacts" / "screenshots" / "funds.png").write_bytes(b"png")
    (run / "manifest.json").write_text(
        json.dumps(
            {
                "run_id": "r3",
                "workflow_id": "audit",
                "parameters": {"broker_name": "Example Broker"},
            }
        )
    )
    (run / "result.json").write_text(json.dumps({"status": "MACRO_SUCCESS"}))
    events = [
        {"event": "broker_session", "selected": True},
        {
            "event": "order_status_verification",
            "phase": "route",
            "verified": True,
            "observed_statuses": ["KSGT"],
        },
        {"event": "money_verification", "verified": True},
        {"event": "order_status_verification", "phase": "pending", "verified": True},
        {"event": "order_status_verification", "phase": "cancelled", "verified": True},
        {"event": "step", "index": 4, "action": {"evidence_role": "funds_pre"}},
        {
            "event": "observation",
            "index": 4,
            "phase": "post",
            "screenshot_path": "artifacts/screenshots/funds.png",
        },
    ]
    (run / "journal.jsonl").write_text("\n".join(json.dumps(event) for event in events) + "\n")

    row = build_audit_row(run)
    output = generate_audit_report([row], tmp_path / "summary.html")
    content = output.read_text()
    assert "关键截图证据" in content
    assert "资金查询（下单前）" in content
    assert "data:image/png;base64" in content


def test_audit_report_shows_interruption_screenshot_only_for_failed_run(tmp_path):
    run = tmp_path / "run"
    (run / "artifacts" / "screenshots").mkdir(parents=True)
    (run / "artifacts" / "screenshots" / "interrupted.png").write_bytes(b"png")
    (run / "manifest.json").write_text(
        json.dumps(
            {
                "run_id": "r4",
                "workflow_id": "audit",
                "parameters": {"broker_name": "Example Broker"},
            }
        )
    )
    (run / "result.json").write_text(json.dumps({"status": "UNKNOWN_OUTCOME"}))
    events = [
        {
            "event": "interruption",
            "status": "UNKNOWN_OUTCOME",
            "screenshot_path": "artifacts/screenshots/interrupted.png",
        }
    ]
    (run / "journal.jsonl").write_text(json.dumps(events[0]) + "\n")

    row = build_audit_row(run)
    output = generate_audit_report([row], tmp_path / "summary.html")
    content = output.read_text()
    assert row["evidence"]["interruption"][0]["label"] == "中断时截图"
    assert "中断时截图" in content


def test_audit_report_infers_unknown_after_high_risk_action(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    (run / "manifest.json").write_text(
        json.dumps(
            {
                "run_id": "r5",
                "workflow_id": "audit",
                "parameters": {"broker_name": "Example Broker"},
            }
        )
    )
    (run / "result.json").write_text(json.dumps({"status": "FAILED"}))
    events = [
        {
            "event": "step",
            "action_type": "tap_selector",
            "status": "VERIFIED",
            "action": {"risk": "high"},
        },
        {"event": "order_status_verification", "phase": "pending", "verified": False},
    ]
    (run / "journal.jsonl").write_text("\n".join(json.dumps(event) for event in events) + "\n")

    row = build_audit_row(run)
    assert row["conclusion"] == "未知"
    assert any("副作用结果：未知" in note for note in row["notes"])


def _write_audit_run(path, *, broker, status, events, failure_reason=None, manual_review=False):
    path.mkdir(parents=True, exist_ok=True)
    (path / "manifest.json").write_text(
        json.dumps(
            {
                "run_id": path.name,
                "workflow_id": "audit",
                "parameters": {"broker_name": broker},
            }
        )
    )
    result = {"status": status}
    if failure_reason:
        result["failure_reason"] = failure_reason
    if manual_review:
        result["details"] = {"manual_review_required": True}
    (path / "result.json").write_text(json.dumps(result))
    (path / "journal.jsonl").write_text(
        "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n"
    )
    return path


def test_audit_report_collapses_insufficient_funds_rejection_and_downstream_failures(tmp_path):
    place = _write_audit_run(
        tmp_path / "place",
        broker="国金证券",
        status="UNKNOWN_OUTCOME",
        events=[
            {"event": "broker_session", "selected": True},
            {"event": "money_verification", "label": "pre_order_funds_check", "verified": True},
            {
                "event": "step",
                "action_type": "tap_selector",
                "status": "VERIFIED",
                "action": {"risk": "high"},
            },
            {
                "event": "divergence",
                "observed_state": {
                    "nodes": [
                        {
                            "text": "当前账户888****881可用资金不足 ,还差0.430元 "
                            "报错：可用资金不足，请检查委托数量是否超限，也可点击转入资金可前往银证转帐。"
                        }
                    ]
                },
            },
        ],
        failure_reason="unknown_outcome: action failed: tap_selector",
    )
    cancel = _write_audit_run(
        tmp_path / "cancel",
        broker="国金证券",
        status="MACRO_SUCCESS",
        events=[{"event": "cancel_target", "found": True}],
    )
    verify = _write_audit_run(
        tmp_path / "verify",
        broker="国金证券",
        status="FAILED",
        events=[
            {"event": "broker_session", "selected": True},
            {
                "event": "order_status_verification",
                "phase": "cancelled",
                "verified": False,
                "observed_statuses": ["未知状态"],
            },
        ],
        failure_reason="请人工核对委托和券商业务时段（开市、休市或清算）。",
        manual_review=True,
    )

    row = build_merged_audit_row([place, cancel, verify], broker_name="国金证券")
    assert row["conclusion"] == "失败"
    assert row["order"] == "失败"
    assert row["cancel"] == "—"
    assert row["notes"] == [
        "下单失败：可用资金不足（还差0.430元），未形成有效委托；撤单与核验不适用"
    ]
    assert not any("运行状态" in note or "撤单状态" in note for note in row["notes"])
    assert not any("请人工核对委托和券商业务时段" in note for note in row["notes"])


def test_audit_report_aggregates_matching_pre_and_post_funds_warnings(tmp_path):
    run = _write_audit_run(
        tmp_path / "run",
        broker="中金财富",
        status="MACRO_SUCCESS",
        events=[
            {"event": "broker_session", "selected": True},
            {
                "event": "order_status_verification",
                "phase": "route",
                "verified": True,
                "observed_statuses": ["KSGT"],
            },
            {"event": "order_status_verification", "phase": "pending", "verified": True},
            {"event": "order_status_verification", "phase": "cancelled", "verified": True},
            {
                "event": "money_verification",
                "label": "pre_order_funds_check",
                "verified": False,
                "calculated_value": 434.2,
                "target_value": 447.25,
                "difference": -13.05,
            },
            {
                "event": "money_verification",
                "label": "post_cancel_funds_check",
                "verified": False,
                "calculated_value": 434.2,
                "target_value": 447.25,
                "difference": -13.05,
            },
        ],
    )
    row = build_audit_row(run)
    assert row["funds"] == "警告"
    assert row["notes"] == [
        "资金核对: 可用+总市值=434.20, 总资产=447.25, 差值=-13.05（下单前、撤单后一致）"
    ]


def test_audit_report_aggregates_same_difference_with_different_funds_values(tmp_path):
    run = _write_audit_run(
        tmp_path / "run",
        broker="金融街证券",
        status="MACRO_SUCCESS",
        events=[
            {"event": "broker_session", "selected": True},
            {
                "event": "order_status_verification",
                "phase": "route",
                "verified": True,
                "observed_statuses": ["KSGT"],
            },
            {"event": "order_status_verification", "phase": "pending", "verified": True},
            {"event": "order_status_verification", "phase": "cancelled", "verified": True},
            {
                "event": "money_verification",
                "label": "pre_order_funds_check",
                "verified": False,
                "calculated_value": 26953.3,
                "target_value": 27915.66,
                "difference": -962.36,
            },
            {
                "event": "money_verification",
                "label": "post_cancel_funds_check",
                "verified": False,
                "calculated_value": 26987.3,
                "target_value": 27949.66,
                "difference": -962.36,
            },
        ],
    )
    row = build_audit_row(run)
    assert row["notes"] == [
        "资金核对: 差值一致 -962.36"
        "（下单前 可用+总市值=26953.30, 总资产=27915.66；"
        "撤单后 可用+总市值=26987.30, 总资产=27949.66）"
    ]


def test_audit_report_collapses_blocked_place_stage_before_any_order(tmp_path):
    run = _write_audit_run(
        tmp_path / "run",
        broker="中金财富",
        status="BLOCKED",
        events=[{"event": "broker_session", "selected": True}],
        failure_reason="guarded tap target not ready or tap failed",
    )
    row = build_audit_row(run)
    assert row["conclusion"] == "失败"
    assert row["notes"] == [
        "下单阶段未完成（BLOCKED：guarded tap target not ready or tap failed），"
        "未形成有效委托；撤单与核验不适用"
    ]


def test_audit_report_shows_portal_timeout_as_blocked_place_cause(tmp_path):
    run = _write_audit_run(
        tmp_path / "run",
        broker="国金证券",
        status="BLOCKED",
        events=[
            {"event": "broker_session", "selected": True},
            {
                "event": "tap_readiness_blocked",
                "selector": {"text": "交易"},
                "reason": "Portal observation failed (TimeoutError)",
            },
        ],
        failure_reason=(
            "guarded tap target not ready or tap failed "
            "(Portal observation failed (TimeoutError))"
        ),
    )
    row = build_audit_row(run)
    assert row["notes"] == [
        "下单阶段未完成（BLOCKED：guarded tap target not ready or tap failed；"
        "Portal 快照超时（TimeoutError）），未形成有效委托；撤单与核验不适用"
    ]

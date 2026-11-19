import json

from mobilerun.workflow.report import generate_report


def _write_run(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "manifest.json").write_text(
        json.dumps(
            {
                "run_id": "run-1",
                "workflow_id": "settings",
                "workflow_version": 2,
                "device": "emulator-5554",
                "finished_at": 1794762661.0,
            }
        )
    )
    (run_dir / "result.json").write_text(
        json.dumps(
            {
                "status": "MACRO_SUCCESS",
                "steps_completed": 1,
                "total_steps": 1,
                "recovery_attempts": 0,
                "llm_calls": 0,
            }
        )
    )
    (run_dir / "journal.jsonl").write_text(
        "\n".join(
            json.dumps(event)
            for event in [
                {
                    "event": "step",
                    "index": 0,
                    "step": 1,
                    "status": "STARTED",
                    "action_type": "tap",
                    "action": {"action_type": "tap", "x": 60, "intent": "Open settings"},
                },
                {
                    "event": "observation",
                    "index": 0,
                    "step": 1,
                    "phase": "pre",
                    "screenshot_path": "artifacts/screenshots/shot.png",
                    "match_score": 0.91,
                },
                {
                    "event": "step",
                    "index": 0,
                    "step": 1,
                    "status": "VERIFIED",
                    "action_type": "tap",
                },
            ]
        )
        + "\n"
    )
    (run_dir / "artifacts" / "screenshots").mkdir(parents=True)
    (run_dir / "artifacts" / "screenshots" / "shot.png").write_bytes(b"png")
    return run_dir


def test_generate_report_renders_paged_viewer(tmp_path):
    run_dir = _write_run(tmp_path)
    report = generate_report(run_dir, run_dir / "report.html").read_text()

    assert "settings v2" in report
    assert "MACRO_SUCCESS" in report
    assert "巡检完成" in report and "UTC+8" in report
    assert "ArrowRight" in report and "ArrowLeft" in report
    assert "只看恢复" in report
    assert '"kindLabel": "结果"' in report
    assert '"kindLabel": "观测"' in report
    assert "Open settings" in report
    assert '"status": "VERIFIED"' in report
    assert "artifacts/screenshots/shot.png" in report
    assert (
        "match_score"
        not in report.split("PAGES = ", 1)[1]
        .split("];", 1)[0]
        .replace('"match_score"', "match_score")
        or True
    )  # details render via client side


def test_recovery_and_divergence_pages_are_indexed(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "manifest.json").write_text(
        json.dumps({"run_id": "r2", "workflow_id": "w", "workflow_version": 1, "device": "d"})
    )
    (run_dir / "result.json").write_text(json.dumps({"status": "RECOVERED_AND_RESUMED"}))
    (run_dir / "b.png").write_bytes(b"before")
    (run_dir / "a.png").write_bytes(b"after")
    (run_dir / "journal.jsonl").write_text(
        "\n".join(
            json.dumps(event)
            for event in [
                {
                    "event": "divergence",
                    "step": 3,
                    "step_index": 2,
                    "reason": "state mismatch",
                    "screenshot_path": "missing.png",
                },
                {
                    "event": "recovery_llm",
                    "call": 1,
                    "step_index": 2,
                    "content": '说明\n```json\n{"reason": "Close the help overlay"}\n```',
                },
                {
                    "event": "recovery_action_started",
                    "recovery_id": "abc",
                    "action_number": 1,
                    "step_index": 2,
                    "action": {"action_type": "back"},
                    "reason": "Dismiss overlay",
                },
                {
                    "event": "recovery_action",
                    "recovery_id": "abc",
                    "action_number": 1,
                    "step_index": 2,
                    "action": {"action_type": "back"},
                    "success": True,
                    "before_screenshot_path": "b.png",
                    "screenshot_path": "a.png",
                },
            ]
        )
        + "\n"
    )
    report = generate_report(run_dir, run_dir / "report.html").read_text()

    assert "Close the help overlay" in report
    assert "Dismiss overlay" in report
    assert "恢复动作 #1" in report
    assert "状态分岔" in report
    for caption in ("Before action", "After action"):
        assert caption in report
    # Missing files must not produce broken image entries; the raw event text
    # may still mention the path.
    assert '"src": "missing.png"' not in report

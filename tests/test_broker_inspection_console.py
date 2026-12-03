import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from mobilerun.macro.contracts import RunResult
from mobilerun.macro.replay import MacroPlayer
from mobilerun.workflow.audit_report import collect_audit_rows
from mobilerun.workflow.cli import workflow_cli
from mobilerun.workflow.registry import WorkflowRegistry

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/broker_inspection.sh"


def test_inspection_script_streams_both_phases_to_one_file(tmp_path, monkeypatch):
    def stub(name, code):
        path = tmp_path / name
        path.write_text(f"#!/usr/bin/env bash\n{code}\n")
        path.chmod(0o700)

    stub("adb", 'echo "fake device list"')
    stub("date", '[[ $TZ == Asia/Shanghai ]] && echo 2026-04-08_00-01-00')
    stub(
        "uv",
        """case "$3 $4" in
    'doctor --device') echo "doctor on $5"; echo 'doctor stderr' >&2 ;;
    'workflow broker-run')
        printf 'workflow started: %s\\n' "$*"
        while [[ ! -f finish ]]; do sleep 0.05; done
        echo 'workflow stderr' >&2
        exit 7 ;;
    *) echo "$3 $4" ;;
esac""",
    )
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    command = ["bash", str(SCRIPT)]
    preflight = subprocess.run(
        [*command, "preflight", "inspection", "1", "test-device"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    run_dir = next((tmp_path / "workflows/inspection/runs/2026-04-08").iterdir())
    assert run_dir.name.startswith("2026-04-08_00-01-00_")
    log = run_dir / "console.log"
    assert str(log.relative_to(tmp_path)) in preflight.stdout
    assert "doctor on test-device\ndoctor stderr" in log.read_text()

    run = [*command, "run", str(run_dir.relative_to(tmp_path)), "example"]
    unconfirmed = subprocess.run(run, cwd=tmp_path, capture_output=True, timeout=10)
    assert unconfirmed.returncode != 0
    assert "workflow started" not in log.read_text()

    with subprocess.Popen(
        [*run, "--confirm-side-effect"],
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            deadline = time.monotonic() + 5
            while "workflow started" not in log.read_text() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert process.poll() is None
            assert f"--run-id {run_dir.name}" in log.read_text()
            assert "--version 1 --device test-device" in log.read_text()
        finally:
            (tmp_path / "finish").touch()
            stdout, _ = process.communicate(timeout=10)
        assert process.returncode == 7
        assert "workflow stderr" in stdout
        assert "workflow stderr\nworkflow broker-run: exit 7" in log.read_text()

    repeated = subprocess.run(
        [*run, "--confirm-side-effect"], cwd=tmp_path, capture_output=True, timeout=10
    )
    assert repeated.returncode != 0
    assert log.read_text().count("workflow started") == 1


@pytest.mark.parametrize("bucket", ["", "2026-04-08"])
def test_broker_cli_uses_reserved_directory_and_will_not_reuse_it(tmp_path, monkeypatch, bucket):
    root = tmp_path / "workflows"
    registry = WorkflowRegistry(root)
    source = tmp_path / "macro.json"
    source.write_text(
        json.dumps(
            {
                "macro_schema_version": "2.0",
                "actions": [{"action_type": "wait", "duration": 0, "pre_state": {"nodes": []}}],
            }
        )
    )
    registry.import_macro(source, workflow_id="inspection")
    registry.activate("inspection", version=1)
    profile = tmp_path / "profiles.yaml"
    profile.write_text("brokers:\n  example:\n    broker_name: example\n")
    run_dir = root / "inspection/runs" / bucket / "2026-04-08_00-01-00_reserved"
    run_dir.mkdir(parents=True)
    console_log = run_dir / "console.log"
    console_log.write_text("doctor output\n")
    replay_count = 0

    async def fake_replay(self, macro):
        nonlocal replay_count
        replay_count += 1
        assert self.journal.path == run_dir / "journal.jsonl"
        return RunResult(status="MACRO_SUCCESS")

    monkeypatch.setattr(MacroPlayer, "replay_macro_result", fake_replay)
    monkeypatch.setattr("mobilerun.workflow.cli.generate_audit_report", lambda *args: None)
    args = [
        "--root",
        str(root),
        "broker-run",
        "--workflow",
        "inspection",
        "--broker",
        "example",
        "--profile",
        str(profile),
        "--device",
        "test-device",
        "--confirm-side-effect",
        "--run-id",
    ]
    runner = CliRunner()
    result = runner.invoke(workflow_cli, [*args, run_dir.name])
    assert result.exit_code == 0, result.exception
    assert console_log.read_text() == "doctor output\n"
    assert json.loads(result.output)["details"]["console_log"] == str(console_log)
    assert (run_dir / "result.json").is_file()
    for invalid_id in (run_dir.name, "../outside", "unreserved"):
        assert runner.invoke(workflow_cli, [*args, invalid_id]).exit_code != 0
    assert replay_count == 1

    preflight_only = run_dir.with_name("2026-04-08_00-02-00_pending")
    preflight_only.mkdir()
    (preflight_only / "console.log").write_text("doctor only\n")
    assert registry.report("inspection") == run_dir / "report.html"
    assert collect_audit_rows(root, [("inspection", None)])[0]["run_id"] == run_dir.name
    assert registry.runs("inspection")[0]["details"]["run_dir"] == str(run_dir)

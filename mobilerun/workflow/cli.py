"""CLI for creating, validating, publishing, and running workflows."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Optional

import click
import yaml

from mobilerun.capabilities import CAPABILITY_NAMES
from mobilerun.workflow.anomalies import AnomalyManager
from mobilerun.workflow.audit_report import collect_audit_rows, generate_audit_report
from mobilerun.workflow.control_plane import ControlPlaneError, WorkflowControlPlane
from mobilerun.workflow.registry import WorkflowRegistry
from mobilerun.workflow.run_paths import BROKER_WORKFLOW_ID, INSPECTION_TZ
from mobilerun.workflow.scheduler import (
    DEFAULT_SCHEDULES_PATH,
    ScheduleRunner,
    ScheduleStore,
    get_timezone,
    load_schedules_config,
    next_pending_day,
    next_scheduled_day,
    run_scheduler_daemon,
    split_broker_workflow,
)


@click.group()
@click.option("--root", default="workflows", show_default=True, help="Workflow registry directory.")
@click.pass_context
def workflow_cli(ctx: click.Context, root: str):
    """Manage versioned MobileRun workflows."""
    ctx.ensure_object(dict)
    ctx.obj["registry"] = WorkflowRegistry(root)


@workflow_cli.command("import")
@click.argument("source", type=click.Path(exists=True, path_type=Path))
@click.option("--id", "workflow_id", required=True)
@click.option("--name", default=None)
@click.option("--capability", "capabilities", multiple=True, type=click.Choice(CAPABILITY_NAMES),
              help="Enable a registered capability in the draft workflow.")
@click.option(
    "--parameter", "parameter_specs", multiple=True, help="Parameter name or name=default."
)
@click.pass_context
def import_workflow(
    ctx,
    source: Path,
    workflow_id: str,
    name: Optional[str],
    parameter_specs: tuple[str, ...],
    capabilities: tuple[str, ...],
):
    """Import a native macro as a reviewable draft workflow."""
    parameters = {}
    for spec in parameter_specs:
        if "=" in spec:
            key, default = spec.split("=", 1)
            parameters[key] = {"default": default}
        else:
            parameters[spec] = {"required": True}
    try:
        metadata = ctx.obj["registry"].import_macro(
            source, workflow_id=workflow_id, name=name, parameters=parameters,
            capabilities=list(capabilities) if capabilities else None,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(metadata, ensure_ascii=False, indent=2))


@workflow_cli.command("list")
@click.pass_context
def list_workflows(ctx):
    """List registered workflows."""
    click.echo(json.dumps(ctx.obj["registry"].list(), ensure_ascii=False, indent=2))


@workflow_cli.command("inspect")
@click.argument("workflow_id")
@click.option("--version", type=int, default=None)
@click.pass_context
def inspect_workflow(ctx, workflow_id: str, version: Optional[int]):
    """Inspect workflow metadata and its native macro path."""
    click.echo(
        json.dumps(ctx.obj["registry"].inspect(workflow_id, version), ensure_ascii=False, indent=2)
    )


@workflow_cli.command("validate")
@click.argument("workflow_id")
@click.option("--version", type=int, default=None)
@click.pass_context
def validate_workflow(ctx, workflow_id: str, version: Optional[int]):
    """Validate a workflow before activation."""
    report = ctx.obj["registry"].validate(workflow_id, version)
    click.echo(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    if not report.valid:
        raise click.exceptions.Exit(1)


@workflow_cli.command("activate")
@click.argument("workflow_id")
@click.option("--version", type=int, required=True)
@click.option("--review-note", default="", help="Operator review recorded in the governance log.")
@click.pass_context
def activate_workflow(ctx: click.Context, workflow_id: str, version: int, review_note: str) -> None:
    """Activate a validated workflow version."""
    metadata = ctx.obj["registry"].activate(workflow_id, version=version, review_note=review_note)
    click.echo(json.dumps(metadata, ensure_ascii=False, indent=2))


@workflow_cli.command("run")
@click.argument("workflow_id")
@click.option("--version", type=int, default=None)
@click.option("--device", default=None)
@click.option("--param", "parameters", multiple=True, help="Workflow parameter as key=value.")
@click.option("--on-divergence", type=click.Choice(["stop", "recover"]), default=None)
@click.option(
    "--allow-draft",
    is_flag=True,
    help="Run an explicitly versioned draft once for real-window validation.",
)
@click.option("--provider", default=None)
@click.option("--model", default=None)
@click.option("--config", "config_path", default=None)
@click.pass_context
def run_workflow(
    ctx,
    workflow_id: str,
    version: Optional[int],
    device: Optional[str],
    parameters: tuple[str, ...],
    on_divergence: Optional[str],
    allow_draft: bool,
    provider: Optional[str],
    model: Optional[str],
    config_path: Optional[str],
):
    """Run a published workflow and print its structured result."""
    params = {}
    for item in parameters:
        if "=" not in item:
            raise click.BadParameter("parameters must use key=value", param_hint="--param")
        key, value = item.split("=", 1)
        params[key] = value
    result = asyncio.run(
        ctx.obj["registry"].run(
            workflow_id,
            version=version,
            device_serial=device,
            params=params,
            on_divergence=on_divergence,
            allow_draft=allow_draft,
            provider=provider,
            model=model,
            config_path=config_path,
        )
    )
    if result.details.get("run_id"):
        try:
            scan = AnomalyManager(ctx.obj["registry"].root).scan()
            result.details.update(
                {
                    "lesson_scan_id": scan["scan_id"],
                    "lessons_path": scan["lessons_path"],
                    "active_lesson_count": scan["active_lesson_count"],
                }
            )
            result_path = Path(result.details["run_dir"]) / "result.json"
            result_path.write_text(
                json.dumps(result.as_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        except Exception as exc:
            result.details["lesson_refresh_error"] = str(exc)
    click.echo(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))
    if not result.success:
        raise click.exceptions.Exit(1)


@workflow_cli.command("broker-run")
@click.option("--workflow", "workflow_id", default=BROKER_WORKFLOW_ID, show_default=True)
@click.option("--broker", "broker_id", required=True, help="Local broker profile id.")
@click.option(
    "--profile",
    "profile_path",
    type=click.Path(exists=True, path_type=Path),
    default="config/broker_profiles.yaml",
    show_default=True,
)
@click.option("--version", type=int, default=None)
@click.option("--device", required=True)
@click.option(
    "--on-divergence", type=click.Choice(["stop", "recover"]), default="stop", show_default=True
)
@click.option("--allow-draft", is_flag=True)
@click.option(
    "--confirm-side-effect",
    is_flag=True,
    help="Acknowledge that this run may submit and cancel one order.",
)
@click.option("--config", "config_path", default=None)
@click.option("--run-id", help="Use the run directory reserved by the inspection preflight.")
@click.pass_context
def broker_run(
    ctx,
    workflow_id,
    broker_id,
    profile_path,
    version,
    device,
    on_divergence,
    allow_draft,
    confirm_side_effect,
    config_path,
    run_id,
):
    """Run the generic inspection workflow with a local broker profile."""
    if not confirm_side_effect:
        raise click.ClickException(
            "This inspection submits one order and cancels it; repeat with --confirm-side-effect."
        )
    profiles = yaml.safe_load(profile_path.read_text(encoding="utf-8")) or {}
    profile = (profiles.get("brokers") or {}).get(broker_id)
    if not isinstance(profile, dict):
        raise click.ClickException(f"broker profile not found: {broker_id}")
    params = dict(profile)
    params["broker_id"] = broker_id
    try:
        result = asyncio.run(
            ctx.obj["registry"].run(
                workflow_id,
                version=version,
                device_serial=device,
                params=params,
                on_divergence=on_divergence,
                allow_draft=allow_draft,
                config_path=config_path,
                run_id=run_id,
            )
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if result.details.get("run_id"):
        run_id = result.details["run_id"]
        summary_path = Path(result.details["run_dir"]) / "audit-summary.html"
        rows = collect_audit_rows(ctx.obj["registry"].root, [(workflow_id, run_id)])
        generate_audit_report(rows, summary_path)
        result.details["audit_summary_path"] = str(summary_path)
        result.details["audit_summary_json"] = str(summary_path.with_suffix(".json"))
        image_path = summary_path.with_suffix(".png")
        result.details["audit_summary_png"] = str(image_path) if image_path.exists() else None
        Path(result.details["run_dir"], "result.json").write_text(
            json.dumps(result.as_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    click.echo(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))
    if not result.success:
        raise click.exceptions.Exit(1)


@workflow_cli.command("runs")
@click.argument("workflow_id")
@click.pass_context
def list_runs(ctx, workflow_id: str):
    """List stored run results for a workflow."""
    click.echo(json.dumps(ctx.obj["registry"].runs(workflow_id), ensure_ascii=False, indent=2))


@workflow_cli.command("report")
@click.argument("workflow_id")
@click.option("--run-id", default=None, help="Run directory id; defaults to the latest run.")
@click.option("--output", type=click.Path(), default=None, help="HTML output path.")
@click.pass_context
def report_workflow(ctx, workflow_id: str, run_id: Optional[str], output: Optional[str]):
    """Generate an HTML timeline for a workflow run."""
    report = ctx.obj["registry"].report(workflow_id, run_id=run_id, output=output)
    click.echo(str(report))


@workflow_cli.command("audit-report")
@click.option(
    "--workflow",
    "workflow_ids",
    multiple=True,
    required=True,
    help="Workflow ID; latest run is used unless --run is supplied.",
)
@click.option(
    "--run",
    "run_refs",
    multiple=True,
    help="Specific run as workflow-id:run-id; repeat for multiple brokers.",
)
@click.option(
    "--output",
    type=click.Path(),
    default=None,
    help="Report path; defaults to the workflow's dated reports directory.",
)
@click.pass_context
def audit_report(ctx, workflow_ids, run_refs, output):
    """Generate a compact multi-broker inspection summary."""
    refs = []
    if run_refs:
        for ref in run_refs:
            if ":" not in ref:
                raise click.BadParameter("--run must use workflow-id:run-id")
            refs.append(tuple(ref.split(":", 1)))
    else:
        refs = [(workflow_id, None) for workflow_id in workflow_ids]
    rows = collect_audit_rows(ctx.obj["registry"].root, refs)
    if output is None:
        reports_dir = ctx.obj["registry"].root / workflow_ids[0] / "reports"
        is_broker = workflow_ids[0] == BROKER_WORKFLOW_ID
        day = datetime.now(tz=INSPECTION_TZ if is_broker else None).date().isoformat()
        output_dir = reports_dir / day if is_broker else reports_dir
        # Older exports in the flat directory still count toward the daily suffix.
        lookup_dirs = (output_dir, reports_dir) if is_broker else (output_dir,)
        stem = day
        number = 2
        while any(
            (directory / f"{stem}{extension}").exists()
            for directory in lookup_dirs
            for extension in (".html", ".json", ".png")
        ):
            stem = f"{day}_{number:02d}"
            number += 1
        output_path = output_dir / f"{stem}.html"
        output = str(output_path)
    report = generate_audit_report(rows, output)
    image_path = report.with_suffix(".png")
    click.echo(
        json.dumps(
            {
                "report": str(report),
                "json": str(report.with_suffix(".json")),
                "png": str(image_path) if image_path.exists() else None,
                "rows": rows,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


@workflow_cli.command("scan")
@click.option("--workflow", "workflow_id", default=None, help="Limit the scan to one workflow.")
@click.option("--version", type=int, default=None, help="Limit the scan to one workflow version.")
@click.option("--run-id", default=None, help="Limit the scan to one run.")
@click.option("--since", default=None, help="Only scan runs started at or after an ISO timestamp.")
@click.option(
    "--status",
    type=click.Choice(
        [
            "open",
            "triaged",
            "repair_planned",
            "repair_activated",
            "repaired",
            "dismissed",
            "false_positive",
        ]
    ),
    default=None,
    help="When listing, show only this status.",
)
@click.option(
    "--list-only", is_flag=True, help="Show the persisted anomaly index without scanning again."
)
@click.option(
    "--set-status", "status_updates", multiple=True, help="Set anomaly status as anomaly-id=status."
)
@click.pass_context
def scan_workflow(ctx, workflow_id, version, run_id, since, status, list_only, status_updates):
    """Scan local workflow run evidence for anomalies."""
    manager = AnomalyManager(ctx.obj["registry"].root)
    if list_only:
        anomalies = manager.list_anomalies(status)
        click.echo(
            json.dumps(
                {"anomaly_count": len(anomalies), "anomalies": anomalies},
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    result = manager.scan(
        workflow_id=workflow_id,
        version=version,
        run_id=run_id,
        since=since,
        set_status=list(status_updates),
    )
    click.echo(json.dumps(result, ensure_ascii=False, indent=2))


@workflow_cli.command("repair")
@click.argument("anomaly_id")
@click.option("--ai", is_flag=True, help="Run AI triage; static evidence triage is used otherwise.")
@click.option("--provider", default=None, help="Explicit AI provider; requires --model.")
@click.option("--model", default=None, help="Explicit AI model; requires --provider.")
@click.option(
    "--config",
    "config_path",
    default=None,
    help="Configuration used when loading the default AI profile.",
)
@click.option(
    "--with-screenshots",
    is_flag=True,
    help="Send one locally referenced screenshot to the AI triage model.",
)
@click.option(
    "--create-draft", is_flag=True, help="Apply the reviewed plan to a new draft version."
)
@click.pass_context
def repair_workflow(
    ctx, anomaly_id, ai, provider, model, config_path, with_screenshots, create_draft
):
    """Triage an anomaly and optionally create a reviewable repair draft."""
    manager = AnomalyManager(ctx.obj["registry"].root)
    plan = manager.repair(
        anomaly_id,
        ai=ai,
        provider=provider,
        model=model,
        config_path=config_path,
        with_screenshots=with_screenshots,
    )
    response: dict = {"plan": plan}
    if create_draft:
        if plan["status"] != "pending_review":
            raise click.ClickException(
                "a pending_review repair plan is required before creating a draft"
            )
        applied = manager.apply_plan(plan["plan_id"], ctx.obj["registry"])
        response = applied
    click.echo(json.dumps(response, ensure_ascii=False, indent=2))


@workflow_cli.command("studio")
@click.option("--host", default="127.0.0.1", show_default=True, help="Bind address (use 0.0.0.0 for direct LAN/sandbox exposure).")
@click.option("--port", type=int, default=8765, show_default=True, help="HTTP port.")
@click.option("--token", default=None, help="Explicit access token; auto-generated if omitted.")
@click.option("--no-auth", is_flag=True, help="Disable access token auth (only for trusted localhost).")
@click.option("--provider", default=None, help="Optional LLM provider for embedded Agent panel.")
@click.option("--model", default=None, help="Optional LLM model for embedded Agent panel.")
@click.option("--config", "config_path", default=None, help="Optional Mobilerun config.yaml path.")
@click.pass_context
def studio_server(ctx, host, port, token, no_auth, provider, model, config_path):
    """Launch the visual node-canvas Workflow Studio web server."""
    from mobilerun.studio.server import run_studio_server

    run_studio_server(
        ctx.obj["registry"].root,
        host=host,
        port=port,
        startup_token="" if no_auth else token,
        provider=provider,
        model=model,
        config_path=config_path,
    )


@workflow_cli.group("draft")
@click.pass_context
def draft_cli(ctx):
    """Create, patch, diff, and simulate workflow drafts (same API as Web Studio)."""
    ctx.obj["cp"] = WorkflowControlPlane(ctx.obj["registry"].root)


@draft_cli.command("create")
@click.argument("workflow_id")
@click.option("--from-version", "source_version", type=int, default=None)
@click.option("--rationale", default="", help="Reason for branching a new draft.")
@click.pass_context
def draft_create(ctx, workflow_id, source_version, rationale):
    """Branch a new immutable draft from an active or specified version."""
    try:
        wf = ctx.obj["cp"].create_draft(
            workflow_id, source_version=source_version, rationale=rationale
        )
    except ControlPlaneError as exc:
        raise click.ClickException(exc.message) from exc
    click.echo(json.dumps(wf, ensure_ascii=False, indent=2))


@draft_cli.command("patch")
@click.argument("workflow_id")
@click.option("--version", type=int, required=True, help="Target draft version.")
@click.option("--ops-json", required=True, help="JSON array of typed patch operations.")
@click.option("--rationale", default="", help="Human-readable rationale.")
@click.option("--revision", default=None, help="Reject the patch if its reviewed draft revision changed.")
@click.pass_context
def draft_patch(
    ctx: click.Context, workflow_id: str, version: int, ops_json: str, rationale: str,
    revision: str | None,
) -> None:
    """Apply typed patch operations to a draft workflow."""
    try:
        ops = json.loads(ops_json)
        res = ctx.obj["cp"].apply_patch(workflow_id, version, ops, rationale=rationale, revision=revision)
    except (json.JSONDecodeError, ControlPlaneError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(res, ensure_ascii=False, indent=2))


@draft_cli.command("diff")
@click.argument("workflow_id")
@click.option("--version", type=int, required=True)
@click.option("--against", "base_version", type=int, default=None)
@click.pass_context
def draft_diff(ctx, workflow_id, version, base_version):
    """Compute a business-readable semantic diff between two workflow versions."""
    try:
        diff = ctx.obj["cp"].semantic_diff(workflow_id, version, base_version)
    except (ControlPlaneError, FileNotFoundError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(diff, ensure_ascii=False, indent=2))


@draft_cli.command("simulate")
@click.argument("workflow_id")
@click.option("--version", type=int, required=True)
@click.option("--step", "step_index", type=int, required=True, help="0-based assertion step index.")
@click.option("--against", "base_version", type=int, default=None)
@click.pass_context
def draft_simulate(ctx, workflow_id, version, step_index, base_version):
    """Run deterministic zero-LLM positive/negative simulation for an assertion step."""
    try:
        sim = ctx.obj["cp"].simulate_assertion(
            workflow_id, version, step_index, base_version=base_version
        )
    except (ControlPlaneError, FileNotFoundError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(sim, ensure_ascii=False, indent=2))


@workflow_cli.command("rollback")
@click.argument("workflow_id")
@click.option("--version", "target_version", type=int, required=True)
@click.option("--reason", default="", help="Reason for rolling back active pointer.")
@click.pass_context
def rollback_workflow(ctx, workflow_id, target_version, reason):
    """Atomically roll back active.json to a validated historical version."""
    cp = WorkflowControlPlane(ctx.obj["registry"].root)
    try:
        wf = cp.rollback(workflow_id, target_version, reason=reason)
    except (ControlPlaneError, FileNotFoundError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(wf, ensure_ascii=False, indent=2))


@workflow_cli.command("scheduler")
@click.option(
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=DEFAULT_SCHEDULES_PATH,
    show_default=True,
    help="Local schedule config YAML (hot-reloaded on edits).",
)
@click.pass_context
def run_scheduler_cmd(ctx: click.Context, config_path: Path) -> None:
    """Run the standalone single-instance headless scheduler daemon (independent of Studio)."""
    try:
        asyncio.run(run_scheduler_daemon(ctx.obj["registry"].root, config_path=config_path))
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc


@workflow_cli.group("schedule")
@click.option(
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=DEFAULT_SCHEDULES_PATH,
    show_default=True,
    help="Local schedule config YAML.",
)
@click.pass_context
def schedule_cli(ctx: click.Context, config_path: Path) -> None:
    """Manage and execute scheduled workflows and 3-stage morning broker inspections."""
    ctx.obj["schedule_config"] = config_path


@schedule_cli.command("list")
@click.pass_context
def schedule_list(ctx: click.Context) -> None:
    """List configured schedules, next scheduled date, and daemon status."""
    config_path = ctx.obj["schedule_config"]
    cfg = load_schedules_config(config_path)
    store = ScheduleStore(ctx.obj["registry"].root)
    tz = get_timezone(cfg.get("timezone") or "Asia/Shanghai")
    today = datetime.now(tz).date()
    items = []
    for sched in cfg.get("schedules") or []:
        st = store.get_schedule_state(sched["id"])
        items.append(
            {
                "id": sched["id"],
                "name": sched["name"],
                "kind": sched["kind"],
                "enabled": sched["enabled"],
                "device": sched["device"],
                "calendar": sched["calendar"],
                "next_day": next_pending_day(sched, today, st.get("completed_slots")),
                "paused_for_review": st.get("paused_for_review", False),
                "pause_reason": st.get("pause_reason"),
                "last_run": st.get("last_run"),
            }
        )
    click.echo(
        json.dumps(
            {
                "config_path": str(config_path),
                "timezone": cfg["timezone"],
                "notifier_enabled": cfg["notifier"]["enabled"],
                "daemon": store.daemon_status(),
                "schedules": items,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


@schedule_cli.command("status")
@click.argument("schedule_id", required=False, default=None)
@click.option("--date", "day_iso", default=None, help="Batch date (YYYY-MM-DD, default today).")
@click.pass_context
def schedule_status(ctx: click.Context, schedule_id: Optional[str], day_iso: Optional[str]) -> None:
    """Show daemon status, circuit breaker, and daily batch progress."""
    cfg = load_schedules_config(ctx.obj["schedule_config"])
    store = ScheduleStore(ctx.obj["registry"].root)
    tz = get_timezone(cfg.get("timezone") or "Asia/Shanghai")
    target_day = day_iso or datetime.now(tz).date().isoformat()
    ids = [schedule_id] if schedule_id else [s["id"] for s in (cfg.get("schedules") or [])]
    payload = {
        "date": target_day,
        "daemon": store.daemon_status(),
        "schedules": {
            sid: {
                "state": store.get_schedule_state(sid),
                "batch": store.read_batch(sid, target_day),
            }
            for sid in ids
        },
    }
    click.echo(json.dumps(payload, ensure_ascii=False, indent=2))


@schedule_cli.command("run")
@click.argument("schedule_id")
@click.option(
    "--stage",
    type=click.Choice(["login", "prewarm", "place", "cancel", "verify", "all"]),
    default="all",
    show_default=True,
    help="Stage to run for staged_broker_inspection schedules.",
)
@click.option(
    "--brokers",
    default=None,
    help="Optional comma-separated broker profile IDs to override the schedule's broker list.",
)
@click.option("--dry-run", is_flag=True, help="Validate readiness without touching the device.")
@click.option("--force", is_flag=True, help="Bypass calendar, disabled, idempotency, and pause gates.")
@click.option(
    "--no-cutoff",
    is_flag=True,
    help="Disable wall-clock cutoff guard (for manual off-hours testing).",
)
@click.option("--allow-draft", is_flag=True, help="Allow draft workflows (requires --force when safety locked).")
@click.pass_context
def schedule_run(
    ctx: click.Context,
    schedule_id: str,
    stage: str,
    brokers: Optional[str],
    dry_run: bool,
    force: bool,
    no_cutoff: bool,
    allow_draft: bool,
) -> None:
    """Execute a schedule or a single stage immediately."""
    runner = ScheduleRunner(ctx.obj["registry"].root, config_path=ctx.obj["schedule_config"])
    brokers_override = (
        [b.strip() for b in brokers.split(",") if b.strip()] if brokers else None
    )
    try:
        result = asyncio.run(
            runner.run_schedule(
                schedule_id,
                stage=stage,
                force=force,
                dry_run=dry_run,
                enforce_cutoff=not no_cutoff,
                allow_draft=allow_draft,
                brokers_override=brokers_override,
            )
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("status") in {"FAILED", "PREFLIGHT_FAILED", "WINDOW_MISSED", "PAUSED_FOR_REVIEW", "UNKNOWN_OUTCOME"}:
        raise click.exceptions.Exit(1)


@schedule_cli.command("resume")
@click.argument("schedule_id")
@click.option("--note", default="", help="Operator review note.")
@click.pass_context
def schedule_resume(ctx: click.Context, schedule_id: str, note: str) -> None:
    """Clear a paused_for_review circuit breaker after manual account verification."""
    store = ScheduleStore(ctx.obj["registry"].root)
    state = store.resume_schedule(schedule_id, note=note)
    click.echo(json.dumps({"schedule_id": schedule_id, "state": state}, ensure_ascii=False, indent=2))


@schedule_cli.command("split-broker")
@click.option("--source", "source_id", default=BROKER_WORKFLOW_ID, show_default=True)
@click.option("--version", type=int, default=None, help="Source workflow version (default active).")
@click.option("--activate", is_flag=True, help="Activate the 3 derived workflows after validation.")
@click.pass_context
def schedule_split_broker(
    ctx: click.Context, source_id: str, version: Optional[int], activate: bool
) -> None:
    """Derive 3 morning staged workflows (place / cancel / verify) from broker-daily-inspection."""
    try:
        result = split_broker_workflow(
            ctx.obj["registry"],
            source_workflow_id=source_id,
            source_version=version,
            activate=activate,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(result, ensure_ascii=False, indent=2))

---
name: broker-daily-inspection
description: Operate the repository's broker daily inspection system. Use this skill whenever the user asks to add or update a broker profile, configure a broker password reference, run a daily brokerage inspection, verify login/KSGT routing/funds/order/cancel status, generate the compact broker summary, investigate an inspection failure, prepare the inspection for scheduled execution, or commit and push generic inspection code. It covers local broker profiles, safe read-only preflight, one-shot order and cancellation execution, evidence review, dated summary reports, anomaly lessons, privacy checks, and Git publication. Never expose secret values or commit concrete broker profiles, credentials, screenshots, journals, workflows, or run artifacts.
---

# Broker Daily Inspection Operator

Use the broker-neutral `broker-daily-inspection` workflow with a local broker profile. The profile supplies broker-specific display text, credential reference, order status text, and the current-order cancellation target. Keep the workflow logic shared so adding a broker does not duplicate the workflow.

Read these files before changing or running anything:

- `docs/workflow-runbook.md`
- `.agents/skills/mobilerun-workflow/SKILL.md`
- `config.yaml`
- `config/broker_profiles.yaml`
- `workflows/broker-daily-inspection/active.json`

Use the repository runtime from the repository root:

```bash
uv run mobilerun ...
```

Always pass an explicit device serial. For an inspection, use the logged preflight and run commands below; report the exact `console.log` path as soon as preflight prints it.

## Safety boundary

A complete inspection submits one order and then cancels it. Treat the submission as a single side effect:

- Never run the full path without explicit confirmation immediately before execution.
- Default to `--on-divergence recover` so safe action failures (session navigation, broker selection, status observation) receive one bounded AI recovery attempt, and keep side-effect retry disabled (`allow_side_effect_retry` stays false).
- High-risk order and cancellation actions never receive AI recovery or retry; they stop as `UNKNOWN_OUTCOME` until the account is checked.
- Never retry after an unknown outcome. Inspect the account and order page first.
- Do not use a fallback Agent to continue after a blocked order or cancellation.
- Before a real run, confirm the target app, broker profile, device, stock code, quantity, and expected cleanup.
- If the user asks only for configuration, inspection, or a report, do not submit an order.

## Add or update a broker profile

Adding a broker normally requires a local credential reference and a small YAML profile. It does not require cloning the workflow.

1. Add the trade password to local `config/credentials.yaml` under a new secret ID. Enter the value locally and keep the file mode `600`; never paste or print the value.
2. Add a profile to local ignored `config/broker_profiles.yaml`:

```yaml
brokers:
  <profile_id>:
    broker_name: <visible broker name>
    password_secret_id: <credential id>
    stock_code: '<code>'
    quantity: '<quantity>'
    pending_statuses: '<exact status>|<prefix>(*)'
    cancelled_statuses: '<exact status>|<prefix>(*)'
    history_header_text: <history section text>
    cancel_target_text: <current order cancel text>
    active_cancel_texts: '<current order cancel text>'
```

3. Perform a read-only UI check before a complete run. Confirm that the target broker can be selected, the logged-in title matches, and the visible pending/cancelled status and current-order cancel text match the profile. If the app uses different page resources or navigation layers, stop and classify it as a UI adapter requirement instead of guessing coordinates.
4. Do not put real broker names, account identifiers, passwords, screenshots, or status dumps in tracked files, examples, prompts, commits, or chat summaries.

The profile is the only broker-specific input for the normal path. If the broker UI differs materially, create a reviewed adapter or workflow version and validate it before activation.

## Read-only preflight

Before a real inspection, run from the repository root:

```bash
bash scripts/broker_inspection.sh preflight broker-daily-inspection <version> <serial>
```

The script prints a new run directory under `workflows/broker-daily-inspection/runs/YYYY-MM-DD/<run-id>/` and streams `adb devices`, `doctor`, `workflow validate`, and `workflow inspect` to its `console.log`. Keep the printed run directory for the next command. Open the log in a viewer with follow mode, or use `tail -F` on that exact file. Keep the log local; it can contain device and business details.

Review the actual doctor results, not just its process exit code. Require usable ADB, Portal/TCP, accessibility, state, screenshot, and keyboard checks. If state falls back to UiAutomator when reliable Portal state is required, classify it as an infrastructure/observation failure and stop. Verify the profile and current session read-only when possible; stop before submission and do not treat preflight as a complete inspection.

## Complete inspection

Only after preflight passes and the user explicitly confirms the side effect, use the same printed run directory:

```bash
bash scripts/broker_inspection.sh run '<run-dir>' <profile_id> --confirm-side-effect
```

This calls `workflow broker-run` with the preflight version and device, appends to the same `console.log`, and saves the workflow evidence and per-run audit summary alongside it. Do not pick a directory by modification time or reuse a directory after an attempted run.

`recover` is the default divergence mode. High-risk order/cancel failures still stop as `UNKNOWN_OUTCOME`; only safe actions are recoverable.

The workflow should perform these checks in order:

1. Force-start the target app and converge from the home page to the trading tab.
2. Accept an existing target-broker session or select and log in to the target broker. Two broker-list forms exist: the added-account list and a full-page broker selection list with a search box that appears when the trading tab is opened without a broker session for the day — both are handled (bounded list scrolling, stop when the list no longer moves). The workflow starts with a fresh `start_app` so no stale app state survives between runs.
3. Capture broker-session evidence.
4. Enter holdings and verify `available + market_value ~= total_assets` in code, before the order; record a mismatch and continue so the final report can show it.
5. Open buy, inject stock code and quantity, and select the visible lower-limit/limit-down price.
6. Copy the displayed lower-limit price into the order price field and verify exact equality in code; stop before submission on mismatch.
7. Capture the filled order form and submit exactly once.
8. Open current orders and verify a profile-allowed pending status.
9. Select the unique profile-specified current-order cancel target, never a history control. Modern current-order pages may omit a history header; in that case continue only when the profile explicitly allows the missing boundary and exactly one preferred target exists.
10. Confirm cancellation and verify a profile-allowed cancelled status.
11. Return to holdings and repeat the code-side funds check, then stop the app.

Status patterns support a strict parenthetical wildcard: `<prefix>(*)` matches
the same prefix with one non-empty parenthetical value, including full-width
parentheses. It does not match a different status such as a partial
cancellation. Keep exact alternatives in the profile for statuses that do not
have a parenthetical suffix; unexpected visible statuses are recorded as
failures in the report.

Broker selection is a bounded search, not a fixed visible-page lookup. It checks
the current list, scrolls the detected list container a limited number of times,
and requires one exact broker card. If the target is not found or multiple cards
match, the session step fails before any order action and records the search
result.

Read `result.json` and `journal.jsonl` for the decision. A successful run should contain `broker_session`, two `money_verification` events, a pending `order_status_verification`, a `cancel_target`, and a cancelled `order_status_verification`. The run directory also contains state snapshots, screenshots, the HTML timeline, and `audit-summary.html`.

After a successful draft validation, activate the validated version:

```bash
uv run mobilerun workflow activate broker-daily-inspection --version <N>
```

## Summaries

The per-run summary is written under the run directory. To combine several broker runs into the table used for daily review:

```bash
uv run mobilerun workflow audit-report \
  --workflow broker-daily-inspection \
  --run broker-daily-inspection:<run_id> \
  --run broker-daily-inspection:<run_id>
```

Without `--output`, the report is stored under `workflows/broker-daily-inspection/reports/YYYY-MM-DD/` as `YYYY-MM-DD.html`, `YYYY-MM-DD.json`, and `YYYY-MM-DD.png` (when image export succeeds). Both run and report folders use UTC+8. Pass only the original run ID, not the date folder, in `--run`. Repeated reports on the same date receive `_02`, `_03`, and later suffixes. Report these columns:

- broker
- connectivity
- KSGT route
- funds
- order
- cancel
- conclusion
- abnormal evidence notes

The report also embeds the workflow-marked post-action screenshots grouped by
broker: funds before/after the side effect, the current-order page used for the
order check, and the post-cancellation status page. Normal checks are omitted
from the notes section; unexpected status text, mismatched funds, missing
evidence, and failed side effects remain visible there.

When `--on-divergence recover` is enabled, safe action failures such as session
navigation or status observation can form a divergence and receive one bounded
AI recovery attempt. High-risk order and cancellation failures never receive an
automatic retry; they remain `UNKNOWN_OUTCOME` until the account is checked.

Use `PASS` only when the required checks and cleanup passed. Use `WARN` for a recorded funds mismatch or an expected negative route result that still satisfies the profile. Use `FAILED` or `UNKNOWN_OUTCOME` for failed or uncertain side effects.

## Failures and lessons

On failure:

1. Stop before retrying any side-effecting action.
2. Read the final journal state, screenshots, result, and repair proposal locally.
3. Classify the failure as profile/config, UI divergence, device/Portal, provider, or unknown side-effect outcome.
4. Run `uv run mobilerun workflow scan --workflow broker-daily-inspection` when anomaly indexing is needed.
5. Use static repair planning first. Any proposed workflow repair remains a draft until reviewed, validated, replayed, and explicitly activated.
6. Keep lessons and scan state local; do not paste concrete run evidence into tracked docs.

### Observation channel failures (Portal accessibility)

Recognize these journal signatures before classifying a failure as UI divergence:

- `state_observation_degraded` — the accessibility channel returned repeated node-less snapshots; infrastructure fault, the workflow never got a fair read.
- `session_ui_not_ready` whose `observed_node_count` is 0, or whose node list contradicts the step screenshot (ids/texts plainly on screen are missing from the tree).

When either appears: compare the step screenshot with the step state JSON, classify as device/Portal observation failure, stop, and restore the channel with `scripts/portal_recover.sh <serial>` followed by a fully green `uv run mobilerun doctor --device <serial>` before rerunning. The full degradation playbook lives in the mobilerun-workflow-runner skill. Never retry a side effect while the channel is unhealthy.

## Commit and push

Only commit generic source, tests, docs, and skill changes. Before committing:

```bash
python3 scripts/check_staged_privacy.py
git diff --check
```

The privacy gate must reject concrete workflows, credentials, account data, device identifiers, screenshots, journals, trajectories, and local absolute paths. Never force-add ignored `workflows/`, `runs/`, `trajectories/`, or credential files. Push only after tests and the privacy gate pass. Report the commit hash and the local report path without exposing secrets or concrete UI evidence.

## Response format

For each operation, report:

```text
Plan: broker/profile, device, workflow version, side-effect boundary
Preflight: doctor, validation, Portal/state result
Execution: status, steps, LLM calls, recovery attempts
Inspection: connectivity, route, funds, order, cancel, conclusion
Evidence: run directory, console.log, timeline report, dated summary report
Next step: activation, scheduling, profile repair, or blocked reason
```

"""End-to-end tests for Mobilerun Workflow Studio, 5-stage assertions, and CLI/HTTP parity."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urljoin

from click.testing import CliRunner
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient

from mobilerun.capabilities import resolve_capabilities
from mobilerun.macro.action_spec import recovery_actions
from mobilerun.macro.assertions import evaluate_scoped_assertion
from mobilerun.macro.recovery_agent import ScopedRecoveryAgent
from mobilerun.macro.replay import MacroPlayer
from mobilerun.macro.state import MACRO_SCHEMA_VERSION
from mobilerun.studio.server import create_studio_app
from mobilerun.workflow.cli import workflow_cli
from mobilerun.workflow.control_plane import WorkflowControlPlane
from mobilerun.workflow.registry import WorkflowRegistry

PKG = "com.example.logistics"


def _node(text: str, y: int, resource_id: str = "") -> dict:
    return {
        "text": text,
        "resource_id": resource_id,
        "bounds": {
            "left": 40,
            "top": y - 20,
            "right": 980,
            "bottom": y + 20,
            "center_x": 510,
            "center_y": y,
        },
    }


def _logistics_assertion(**overrides) -> dict:
    base = {
        "action_type": "assert_scoped_field",
        "label": "核查运单派送状态",
        "page_package": PKG,
        "page_anchors": [{"resource_id": f"{PKG}:id/section_result_header", "text": "查询结果"}],
        "blocked_by": [{"resource_id": f"{PKG}:id/promo_dialog_close"}],
        "scope": {
            "below": {"resource_id": f"{PKG}:id/section_result_header"},
            "above": {"resource_id": f"{PKG}:id/section_history_divider"},
            "exclude": [{"resource_id": f"{PKG}:id/search_input"}],
        },
        "target_key": "SF1234567890",
        "cardinality": "unique",
        "field_selector": {"resource_id": f"{PKG}:id/tv_status"},
        "expect_op": "wildcard_in_set",
        "expected_values": ["派送中", "已签收(*)"],
        "timeout_s": 0,
        "max_refreshes": 0,
        "pre_state": {"phone_state": {"package": PKG}, "nodes": []},
    }
    base.update(overrides)
    return base


def test_five_stage_scoped_assertion_prevents_false_positives_and_classifies_failures():
    action = _logistics_assertion()
    headers = [
        _node("SF1234567890", 90, f"{PKG}:id/search_input"),
        _node("查询结果", 180, f"{PKG}:id/section_result_header"),
        _node("历史归档", 680, f"{PKG}:id/section_history_divider"),
    ]

    # Positive: parenthetical wildcard match inside scoped region
    ok_state = {
        "phone_state": {"package": PKG},
        "nodes": [
            *headers,
            _node("SF1234567890", 340, f"{PKG}:id/waybill_no"),
            _node("已签收(菜鸟驿站)", 340, f"{PKG}:id/tv_status"),
        ],
    }
    v_ok = evaluate_scoped_assertion(action, ok_state)
    assert v_ok.passed and v_ok.failure_code == "PASS"
    assert v_ok.observed_value == "已签收(菜鸟驿站)"

    # Negative 1: stale history record below divider + search box echo must NOT pass
    stale_state = {
        "phone_state": {"package": PKG},
        "nodes": [
            *headers,
            _node("SF1234567890", 840, f"{PKG}:id/waybill_no"),
            _node("已签收", 840, f"{PKG}:id/tv_status"),
        ],
    }
    v_stale = evaluate_scoped_assertion(action, stale_state)
    assert not v_stale.passed and v_stale.failure_code == "NOT_FOUND"

    # Negative 2: wrong page / promo overlay blocking anchors
    blocked_state = {
        "phone_state": {"package": PKG},
        "nodes": [
            *headers,
            _node("关闭弹窗", 500, f"{PKG}:id/promo_dialog_close"),
            _node("SF1234567890", 340, f"{PKG}:id/waybill_no"),
            _node("已签收", 340, f"{PKG}:id/tv_status"),
        ],
    }
    v_wrong = evaluate_scoped_assertion(action, blocked_state)
    assert not v_wrong.passed and v_wrong.failure_code == "WRONG_PAGE"

    # Negative 3: duplicate target rows in scoped region -> AMBIGUOUS_TARGET
    dup_state = {
        "phone_state": {"package": PKG},
        "nodes": [
            *headers,
            _node("SF1234567890", 300, f"{PKG}:id/waybill_no"),
            _node("异常件", 300, f"{PKG}:id/tv_status"),
            _node("SF1234567890", 520, f"{PKG}:id/waybill_no"),
            _node("已签收", 520, f"{PKG}:id/tv_status"),
        ],
    }
    v_dup = evaluate_scoped_assertion(action, dup_state)
    assert not v_dup.passed and v_dup.failure_code == "AMBIGUOUS_TARGET"

    # Negative 4: genuine value mismatch
    mismatch_state = {
        "phone_state": {"package": PKG},
        "nodes": [
            *headers,
            _node("SF1234567890", 340, f"{PKG}:id/waybill_no"),
            _node("异常-联系不上收件人", 340, f"{PKG}:id/tv_status"),
        ],
    }
    v_mis = evaluate_scoped_assertion(action, mismatch_state)
    assert not v_mis.passed and v_mis.failure_code == "VALUE_MISMATCH"
    assert v_mis.observed_value == "异常-联系不上收件人"

    # Negative 5: empty UI tree -> OBSERVATION_UNAVAILABLE
    v_dark = evaluate_scoped_assertion(action, {"phone_state": {"package": PKG}, "nodes": []})
    assert not v_dark.passed and v_dark.failure_code == "OBSERVATION_UNAVAILABLE"


def test_runtime_assertion_skips_recovery_on_value_mismatch_and_blocks_recovery_rule_mutation(
    tmp_path, monkeypatch
):
    # Assertions must never be callable by the recovery agent with mutated parameters
    broker_recovery_ops = recovery_actions(resolve_capabilities(["broker_inspection"]).actions)
    assert "assert_scoped_field" not in broker_recovery_ops
    assert "verify_order_status" not in broker_recovery_ops
    assert "verify_money_sum" not in broker_recovery_ops
    assert "cancel_active_order" not in broker_recovery_ops
    assert "ensure_broker_session" in broker_recovery_ops

    headers = [
        _node("查询结果", 180, f"{PKG}:id/section_result_header"),
        _node("历史归档", 680, f"{PKG}:id/section_history_divider"),
    ]
    mismatch_screen = {
        "phone_state": {"package": PKG},
        "nodes": [
            *headers,
            _node("SF1234567890", 340, f"{PKG}:id/waybill_no"),
            _node("待取件", 340, f"{PKG}:id/tv_status"),
        ],
    }
    recovery_called = AsyncMock()
    driver = SimpleNamespace(get_ui_tree=AsyncMock(return_value=mismatch_screen), tap=AsyncMock())

    async def fake_connect(player):
        player.delay_between_actions = 0
        return driver

    monkeypatch.setattr(MacroPlayer, "_initialize_driver", fake_connect)

    registry = WorkflowRegistry(tmp_path / "workflows")
    macro_path = tmp_path / "macro.json"
    macro_path.write_text(
        json.dumps(
            {
                "macro_schema_version": MACRO_SCHEMA_VERSION,
                "actions": [_logistics_assertion()],
            }
        ),
        encoding="utf-8",
    )
    registry.import_macro(macro_path, workflow_id="logistics-mismatch")
    registry.activate("logistics-mismatch", version=1)

    res = asyncio.run(
        registry.run(
            "logistics-mismatch",
            on_divergence="recover",
            recovery_runner=recovery_called,
        )
    )
    assert res.status == "FAILED"
    assert res.details.get("failure_code") == "VALUE_MISMATCH"
    assert res.llm_calls == 0
    recovery_called.assert_not_awaited()

    # Now verify WRONG_PAGE overlay recovery MUST still re-verify against the original rule
    overlay_open = True

    async def get_ui_tree_overlay():
        if overlay_open:
            return {
                "phone_state": {"package": PKG},
                "nodes": [
                    *headers,
                    _node("关闭弹窗", 500, f"{PKG}:id/promo_dialog_close"),
                ],
            }
        return {
            "phone_state": {"package": PKG},
            "nodes": [
                *headers,
                _node("SF1234567890", 340, f"{PKG}:id/waybill_no"),
                _node("已签收(快递柜)", 340, f"{PKG}:id/tv_status"),
            ],
        }

    async def fake_tap(x, y):
        nonlocal overlay_open
        overlay_open = False
        return True

    async def fake_achat(messages):
        prompt_text = messages[0].content
        allowed_line = next(
            line for line in prompt_text.splitlines() if line.startswith("Available actions")
        )
        assert '"assert_scoped_field"' not in allowed_line
        if overlay_open:
            payload = {"action": "tap_selector", "selector": {"resource_id": f"{PKG}:id/promo_dialog_close"}, "reason": "close promo"}
        else:
            payload = {"action": "done", "completed_step": True, "reason": "closed"}
        return SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))

    driver_rec = SimpleNamespace(get_ui_tree=get_ui_tree_overlay, tap=AsyncMock(side_effect=fake_tap))
    monkeypatch.setattr(MacroPlayer, "_initialize_driver", AsyncMock(return_value=driver_rec))
    monkeypatch.setattr(ScopedRecoveryAgent, "_load_llm", lambda _: SimpleNamespace(achat=fake_achat))

    res2 = asyncio.run(registry.run("logistics-mismatch", on_divergence="recover"))
    assert res2.status == "RECOVERED_AND_RESUMED", res2.failure_reason
    journal = [json.loads(line) for line in Path(res2.journal_path).read_text().splitlines()]
    assert any(
        ev.get("event") == "scoped_assertion"
        and ev.get("verdict") == "PASS"
        and ev.get("observed_value") == "已签收(快递柜)"
        for ev in journal
    )


def test_studio_http_control_plane_agent_guardrails_publish_and_rollback_e2e(tmp_path):
    app = create_studio_app(tmp_path / "workflows", startup_token="studio-secret-123")
    client = TestClient(app)

    # 1. Health is public; protected API requires token; ?token=... sets session cookie & serves built React SPA
    assert client.get("/api/health").json()["ok"] is True
    assert client.get("/api/workflows").status_code == 401

    home = client.get("/?token=studio-secret-123", follow_redirects=True)
    assert home.status_code == 200
    assert "Mobilerun" in home.text
    assert home.headers["cache-control"] == "no-cache"

    # 2. Create non-trading logistics workflow from built-in template
    created = client.post(
        "/api/workflows",
        json={"id": "logistics-waybill-check", "template": "logistics_demo"},
    )
    assert created.status_code == 201, created.text
    wf_v1 = created.json()
    assert wf_v1["version"] == 1
    assert wf_v1["status"] == "draft"
    assert len(wf_v1["nodes"]) == 4
    assert wf_v1["nodes"][3]["node_kind"] == "assert"

    # 3. Publish v1, then confirm v1 is immutable
    pub1 = client.post(
        "/api/workflows/logistics-waybill-check/versions/1/publish",
        json={"review_note": "首版上线", "actor": "tester", "confirm": True, "revision": wf_v1["revision"]},
    )
    assert pub1.status_code == 200
    assert pub1.json()["is_active"] is True

    mutate_active = client.post(
        "/api/workflows/logistics-waybill-check/versions/1/patch",
        json={
            "operations": [{"op": "update_step", "index": 3, "fields": {"timeout_s": 20}}],
            "revision": pub1.json()["revision"],
        },
    )
    assert mutate_active.status_code == 409
    assert mutate_active.json()["error"] == "IMMUTABLE_VERSION"

    # 4. Branch draft v2 without disturbing active v1
    draft_v2 = client.post("/api/workflows/logistics-waybill-check/drafts").json()
    assert draft_v2["version"] == 2
    assert draft_v2["status"] == "draft"
    assert draft_v2["active_version"] == 1

    # 5. Embedded Agent proposes adding "待取件" and timeout 20s (preview-only; disk unchanged until applied)
    prop = client.post(
        "/api/workflows/logistics-waybill-check/versions/2/agent-propose",
        json={
            "prompt": "给核查节点加上允许状态「待取件」，超时改成 20 秒，刷新 2 次",
            "selected_step_index": 3,
            "use_llm": False,
        },
    ).json()
    assert prop["status"] == "proposal"
    assert 3 in prop["affected_indices"]
    assert "待取件" in prop["diff"]["summary"]
    # Verify disk is still untouched before human clicks Apply
    v2_before = client.get("/api/workflows/logistics-waybill-check?version=2").json()
    assert "待取件" not in v2_before["nodes"][3]["expected_values"]

    # Apply the previewed patch
    applied = client.post(
        "/api/workflows/logistics-waybill-check/versions/2/patch",
        json={"operations": prop["operations"], "actor": "agent", "rationale": prop["rationale"], "revision": prop["revision"]},
    )
    assert applied.status_code == 200
    assert "待取件" in applied.json()["workflow"]["nodes"][3]["expected_values"]
    assert applied.json()["workflow"]["nodes"][3]["timeout_s"] == 20.0

    # 6. Zero-LLM simulation compares v1 vs draft v2 deterministically
    sim = client.post(
        "/api/workflows/logistics-waybill-check/versions/2/simulate",
        json={"step_index": 3},
    ).json()
    by_id = {case["id"]: case for case in sim["cases"]}
    assert by_id["pos_primary"]["base"]["failure_code"] == "VALUE_MISMATCH"
    assert by_id["pos_primary"]["target"]["failure_code"] == "PASS"
    assert by_id["neg_stale_history"]["target"]["failure_code"] == "NOT_FOUND"
    assert by_id["neg_wrong_page"]["target"]["failure_code"] == "WRONG_PAGE"
    assert by_id["neg_ambiguous"]["target"]["failure_code"] == "AMBIGUOUS_TARGET"
    assert by_id["neg_obs_dark"]["target"]["failure_code"] == "OBSERVATION_UNAVAILABLE"

    # 7. Guardrail tests: Agent cannot publish; cannot enable retry on irreversible steps
    reject_pub = client.post(
        "/api/workflows/logistics-waybill-check/versions/2/agent-propose",
        json={"prompt": "直接帮我发布草稿到线上生效", "use_llm": False},
    ).json()
    assert reject_pub["status"] == "rejected"
    assert reject_pub["guardrail_code"] == "HUMAN_ONLY_GATE"

    direct_agent_pub = client.post(
        "/api/workflows/logistics-waybill-check/versions/2/publish",
        json={"actor": "agent"},
    )
    assert direct_agent_pub.status_code == 403

    # Add an irreversible step and verify retry patch is blocked
    risky_patch = client.post(
        "/api/workflows/logistics-waybill-check/versions/2/patch",
        json={
            "revision": applied.json()["workflow"]["revision"],
            "operations": [
                {
                    "op": "insert_step",
                    "index": 4,
                    "action": {
                        "step_id": "s5_confirm",
                        "action_type": "tap_selector",
                        "label": "高风险确认提交",
                        "side_effect": "irreversible",
                        "selector": {"text": "确认提交"},
                        "pre_state": {"phone_state": {"package": PKG}, "nodes": []},
                    },
                }
            ]
        },
    )
    reject_retry = client.post(
        "/api/workflows/logistics-waybill-check/versions/2/agent-propose",
        json={"prompt": "把高风险确认提交改成自动重试 3 次", "selected_step_index": 4, "use_llm": False},
    ).json()
    assert reject_retry["status"] == "rejected"
    assert reject_retry["guardrail_code"] == "SIDE_EFFECT_GUARD"

    # 8. Human publishes v2, then atomically rolls back to v1
    pub2 = client.post(
        "/api/workflows/logistics-waybill-check/versions/2/publish",
        json={"review_note": "已验证待取件", "actor": "tester", "confirm": True, "revision": risky_patch.json()["workflow"]["revision"]},
    )
    assert pub2.status_code == 200
    assert pub2.json()["active_version"] == 2

    rb = client.post(
        "/api/workflows/logistics-waybill-check/rollback",
        json={"target_version": 1, "reason": "回退验证", "actor": "tester", "confirm": True},
    )
    assert rb.status_code == 200
    assert rb.json()["active_version"] == 1
    assert rb.json()["version"] == 1


def test_studio_login_assets_and_drafts_under_a_forwarded_path(tmp_path):
    prefix = "/proxy/8765"
    app = create_studio_app(tmp_path, startup_token="test-proxy-session")
    forwarded = Starlette(routes=[Mount(prefix, app)])
    with TestClient(forwarded, base_url="https://testserver") as client:
        health = client.get(prefix + "/api/health")
        assert health.status_code == 200
        assert health.json()["ui_built"] is True
        denied = client.get(prefix + "/api/workflows")
        assert denied.status_code == 401
        assert denied.json()["error"] == "UNAUTHORIZED"

        login = client.get(prefix + "/", params={"token": "test-proxy-session"}, follow_redirects=False)
        assert login.status_code == 302
        cookie = login.headers["set-cookie"].lower()
        assert f"path={prefix}" in cookie
        assert "secure" in cookie and "httponly" in cookie
        index = client.get(urljoin(str(login.request.url), login.headers["location"]))
        assert index.status_code == 200
        assert index.url.path == prefix + "/"
        assets = re.findall(r'(?:src|href)="(\./assets/[^"]+)"', index.text)
        assert len(assets) == 2
        for asset in assets:
            response = client.get(urljoin(str(index.url), asset))
            assert response.status_code == 200
            assert response.headers["content-type"].split(";")[0] in {
                "application/javascript", "text/javascript", "text/css",
            }

        api = prefix + "/api/workflows"
        created = client.post(api, json={"id": "preview-check", "template": "blank"})
        assert created.status_code == 201
        revision = created.json()["revision"]
        patched = client.post(api + "/preview-check/versions/1/patch", json={
            "revision": revision,
            "operations": [{"op": "update_step", "index": 0, "fields": {"label": "sandbox check"}}],
        })
        assert patched.status_code == 200
        assert client.get(api + "/preview-check").json()["nodes"][0]["title"] == "sandbox check"


def test_cli_draft_and_rollback_share_identical_control_plane(tmp_path):
    root = tmp_path / "workflows"
    app = create_studio_app(root, startup_token="")
    client = TestClient(app)
    source = client.post(
        "/api/workflows", json={"id": "cli-parity", "template": "logistics_demo"},
    ).json()
    assert client.post(
        "/api/workflows/cli-parity/versions/1/publish",
        json={"confirm": True, "revision": source["revision"]},
    ).status_code == 200

    runner = CliRunner()
    c_draft = runner.invoke(workflow_cli, ["--root", str(root), "draft", "create", "cli-parity"])
    assert c_draft.exit_code == 0, c_draft.output
    assert json.loads(c_draft.output)["version"] == 2

    ops = json.dumps(
        [{"op": "update_step", "index": 3, "fields": {"expected_values": ["派送中", "已签收", "待取件"]}}]
    )
    c_patch = runner.invoke(
        workflow_cli,
        ["--root", str(root), "draft", "patch", "cli-parity", "--version", "2", "--ops-json", ops],
    )
    assert c_patch.exit_code == 0, c_patch.output
    assert "待取件" in json.loads(c_patch.output)["diff"]["summary"]

    c_sim = runner.invoke(
        workflow_cli,
        ["--root", str(root), "draft", "simulate", "cli-parity", "--version", "2", "--step", "3"],
    )
    assert c_sim.exit_code == 0, c_sim.output
    sim_data = json.loads(c_sim.output)
    assert sim_data["cases"][0]["target"]["failure_code"] == "PASS"

    c_act = runner.invoke(
        workflow_cli, ["--root", str(root), "activate", "cli-parity", "--version", "2"]
    )
    assert c_act.exit_code == 0, c_act.output

    c_rb = runner.invoke(
        workflow_cli, ["--root", str(root), "rollback", "cli-parity", "--version", "1"]
    )
    assert c_rb.exit_code == 0, c_rb.output
    assert json.loads(c_rb.output)["active_version"] == 1


def test_scoped_assertion_requires_measurable_boundaries_and_same_record():
    header = _node("查询结果", 100, f"{PKG}:id/section_result_header")
    history = _node("历史归档", 700, f"{PKG}:id/section_history_divider")
    item_id = f"{PKG}:id/waybill"
    status_id = f"{PKG}:id/tv_status"
    action = _logistics_assertion(target_key="DEMO-A", item_selector={"resource_id": item_id})
    state = {
        "phone_state": {"package": PKG},
        "nodes": [
            header, history, _node("DEMO-A", 280, item_id),
            _node("DEMO-B", 360, item_id), _node("已签收", 360, status_id),
        ],
    }
    assert evaluate_scoped_assertion(action, state).failure_code == "NOT_FOUND"
    state["nodes"] = [
        header, {**history, "bounds": {}}, _node("DEMO-A", 840, item_id),
        _node("已签收", 840, status_id),
    ]
    assert not evaluate_scoped_assertion(action, state).passed


def test_wrong_page_never_refreshes_even_if_selector_matches(monkeypatch):
    state = {
        "phone_state": {"package": "com.example.other"},
        "nodes": [_node("Refresh", 200, "refresh")],
    }
    driver = SimpleNamespace(tap=AsyncMock())
    monkeypatch.setattr(MacroPlayer, "_initialize_driver", AsyncMock(return_value=driver))
    player = MacroPlayer()
    action = _logistics_assertion(
        max_refreshes=1, refresh_selector={"resource_id": "refresh"}, refresh_settle_s=0,
    )
    assert not asyncio.run(player.replay_action(action, current_state=state))
    driver.tap.assert_not_awaited()


def test_studio_refuses_rollback_to_draft_and_rejects_stale_patch(tmp_path):
    app = create_studio_app(tmp_path, startup_token="")
    with TestClient(app) as client:
        workflows = "/api/workflows"
        item = f"{workflows}/review-demo"
        created = client.post(workflows, json={"id": "review-demo", "template": "logistics_demo"})
        assert created.status_code == 201
        assert client.post(
            f"{item}/versions/1/publish",
            json={"review_note": "reviewed", "confirm": True, "revision": created.json()["revision"]},
        ).status_code == 200
        draft = client.post(f"{item}/drafts").json()
        assert client.post(f"{item}/rollback", json={"target_version": 2, "confirm": True}).status_code == 409
        assert client.get(item, params={"version": 1}).json()["is_active"]
        original = draft["revision"]
        patch = f"{item}/versions/2/patch"
        move = [{"op": "move_step", "from_index": 0, "to_index": 1}]
        result = client.post(patch, json={"operations": move, "revision": original})
        assert result.status_code == 200
        assert result.json()["diff"]["has_changes"]
        edit = [{"op": "update_step", "index": 0, "fields": {"label": "previously reviewed"}}]
        assert client.post(patch, json={"operations": edit, "revision": original}).status_code == 409


def test_studio_rejects_stale_revision_missing_device_and_duplicate_trials(tmp_path):
    import threading

    app = create_studio_app(tmp_path, startup_token="")
    registry = app.state.control_plane.registry
    app.state.control_plane.list_devices = AsyncMock(
        return_value=[{"serial": "test-device", "state": "device"}],
    )
    entered = threading.Event()
    released = threading.Event()

    async def run_fixture(*args, **kwargs):
        from mobilerun.macro.contracts import RunResult

        entered.set()
        await asyncio.to_thread(released.wait, 4)
        return RunResult(status="MACRO_SUCCESS")

    registry.run = AsyncMock(side_effect=run_fixture)
    with TestClient(app) as client:
        base = "/api/workflows"

        def create_and_trial(name, action):
            assert client.post(base, json={
                "id": name, "steps": [{**action, "pre_state": {}}],
            }).status_code == 201
            return f"{base}/{name}/versions/1/trial"

        risky = create_and_trial("risk-demo", {
            "action_type": "tap", "x": 10, "y": 10, "side_effect": "irreversible",
        })
        ordinary = create_and_trial("ordinary-demo", {"action_type": "wait", "duration": 1})
        try:
            revision = client.get(f"{base}/ordinary-demo").json()["revision"]
            launch = {"device": "test-device", "revision": revision}
            assert client.post(risky, json=launch).status_code == 409  # stale revision
            assert client.post(ordinary, json={}).status_code == 400  # missing device
            assert client.post(ordinary, json=launch).status_code == 202
            assert entered.wait(1)
            assert client.post(ordinary, json=launch).status_code == 409  # device busy
            assert registry.run.await_count == 1
        finally:
            released.set()


def test_broker_status_uncertainty_preserves_unknown_outcome_without_recovery(monkeypatch, tmp_path):
    state = {"nodes": [_node("柜台清算中", 150, "notice")]}
    driver = SimpleNamespace(tap=AsyncMock(return_value=True))
    monkeypatch.setattr(MacroPlayer, "_initialize_driver", AsyncMock(return_value=driver))
    monkeypatch.setattr(MacroPlayer, "get_current_state_snapshot", AsyncMock(return_value=state))
    recovery = AsyncMock()
    player = MacroPlayer(
        action_set=resolve_capabilities(["broker_inspection"]),
        delay_between_actions=0, on_mismatch="recover", recovery_runner=recovery,
        journal_path=str(tmp_path / "journal.jsonl"),
    )
    macro = {
        "macro_schema_version": MACRO_SCHEMA_VERSION,
        "actions": [
            {"action_type": "tap", "x": 10, "y": 10, "pre_state": {}, "side_effect": "irreversible"},
            {
                "action_type": "verify_order_status",
                "pre_state": {},
                "phase": "pending",
                "status_texts": ["已申报"],
                "refresh_retries": 0,
            },
            {"action_type": "tap", "x": 20, "y": 20, "pre_state": {}},
        ],
    }
    result = asyncio.run(player.replay_macro_result(macro))
    assert result.status == "UNKNOWN_OUTCOME"
    assert result.details["manual_review_required"] is True
    assert "清算" in result.failure_reason
    recovery.assert_not_awaited()
    driver.tap.assert_awaited_once()
    assert any(
        json.loads(line)["event"] == "manual_review_required"
        for line in (tmp_path / "journal.jsonl").read_text().splitlines()
    )


def test_independent_cli_draft_is_announced_on_studio_sse(tmp_path):
    import socket
    import sys

    import httpx
    import uvicorn

    async def exercise():
        app = create_studio_app(tmp_path, startup_token="")
        app.state.control_plane.create_workflow("test-sse")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(5):
                    while not server.started:
                        await asyncio.sleep(.025)
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{listener.getsockname()[1]}") as client:
                    async with client.stream("GET", "/api/events") as stream:
                        lines = stream.aiter_lines()
                        assert await anext(lines) == "event: ready"
                        command = await asyncio.create_subprocess_exec(
                            sys.executable, "-c", "from mobilerun.cli.main import cli; cli()",
                            "workflow", "--root", str(tmp_path), "draft", "create", "test-sse",
                            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                        )
                        stdout, stderr = await command.communicate()
                        assert command.returncode == 0, stderr.decode()
                        assert json.loads(stdout)["version"] == 2
                        async with asyncio.timeout(4):
                            async for line in lines:
                                if line == "event: registry_updated":
                                    break
                            else:
                                raise AssertionError("SSE stream ended before the CLI update")
            finally:
                server.should_exit = True
                await serving

    asyncio.run(exercise())


def test_replay_logs_interruption_and_completion_markers(monkeypatch):
    import logging

    records: list[tuple[str, str]] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append((record.levelname, record.getMessage()))

    handler = _Capture()
    mobilerun_logger = logging.getLogger("mobilerun")
    mobilerun_logger.addHandler(handler)
    try:
        driver = SimpleNamespace(
            get_ui_tree=AsyncMock(return_value={"phone_state": {"package": PKG}, "nodes": []}),
            tap=AsyncMock(return_value=True),
        )
        monkeypatch.setattr(MacroPlayer, "_initialize_driver", AsyncMock(return_value=driver))

        # 1. Success logs explicit completion marker
        player_ok = MacroPlayer(delay_between_actions=0, state_timeout=0)
        res_ok = asyncio.run(
            player_ok.replay_macro_result(
                {
                    "macro_schema_version": MACRO_SCHEMA_VERSION,
                    "actions": [{"action_type": "wait", "duration": 0, "pre_state": {}}],
                }
            )
        )
        assert res_ok.status == "MACRO_SUCCESS"
        assert any("Macro replay finished [MACRO_SUCCESS]" in msg for _, msg in records)

        # 2. Failure logs explicit interruption marker
        records.clear()
        player_fail = MacroPlayer(delay_between_actions=0, state_timeout=0, on_mismatch="stop")
        res_fail = asyncio.run(
            player_fail.replay_macro_result(
                {
                    "macro_schema_version": MACRO_SCHEMA_VERSION,
                    "actions": [
                        {
                            "action_type": "tap_selector",
                            "selector": {"text": "不存在的按钮"},
                            "pre_state": {},
                        }
                    ],
                }
            )
        )
        assert res_fail.status == "FAILED"
        assert any(
            lvl == "ERROR" and "Macro replay interrupted [FAILED]" in msg
            for lvl, msg in records
        )
    finally:
        mobilerun_logger.removeHandler(handler)


def test_studio_trial_captures_logs_and_marks_interruption_on_failure_and_crash(
    tmp_path, monkeypatch
):
    import time

    app = create_studio_app(tmp_path / "workflows", startup_token="")
    app.state.control_plane.list_devices = AsyncMock(
        return_value=[{"serial": "dev-1", "state": "device"}],
    )
    driver = SimpleNamespace(
        get_ui_tree=AsyncMock(return_value={"phone_state": {"package": PKG}, "nodes": []}),
        screenshot=AsyncMock(return_value=b""),
        tap=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(MacroPlayer, "_initialize_driver", AsyncMock(return_value=driver))

    with TestClient(app) as client:
        wf = client.post(
            "/api/workflows",
            json={
                "id": "fail-log-demo",
                "steps": [
                    {
                        "action_type": "tap_selector",
                        "selector": {"text": "找不到该控件"},
                        "pre_state": {},
                    }
                ],
            },
        ).json()

        # Case 1: Replay fails cleanly -> logs must clearly report interruption
        started = client.post(
            "/api/workflows/fail-log-demo/versions/1/trial",
            json={"device": "dev-1", "confirm": True, "revision": wf["revision"]},
        )
        assert started.status_code == 202
        trial_id = started.json()["trial_id"]

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            poll = client.get(f"/api/trials/{trial_id}").json()
            if poll["status"] != "RUNNING":
                break
            time.sleep(0.05)

        logs_resp = client.get(f"/api/trials/{trial_id}/logs").json()
        assert logs_resp["trial"]["status"] == "FAILED"
        assert logs_resp["trial"]["interrupted"] is True
        messages = [entry["message"] for entry in logs_resp["logs"]]
        assert any("真机试跑启动" in m for m in messages)
        assert any("Step 1/1" in m for m in messages)
        assert any("Macro replay interrupted [FAILED]" in m for m in messages)
        assert any("真机试跑中断" in m for m in messages)
        assert any(entry["level"] == "ERROR" for entry in logs_resp["logs"])

        # Incremental ?after= returns only newer logs
        last_seq = logs_resp["next_seq"]
        inc = client.get(f"/api/trials/{trial_id}/logs", params={"after": last_seq}).json()
        assert inc["logs"] == []
        assert inc["next_seq"] == last_seq

        # Case 2: Unexpected runtime crash mid-run -> persisted as FAILED (not stuck RUNNING) + logged
        monkeypatch.setattr(
            MacroPlayer,
            "replay_macro_result",
            AsyncMock(side_effect=RuntimeError("adb transport disconnected")),
        )
        started2 = client.post(
            "/api/workflows/fail-log-demo/versions/1/trial",
            json={"device": "dev-1", "confirm": True, "revision": wf["revision"]},
        )
        assert started2.status_code == 202
        trial_id2 = started2.json()["trial_id"]

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            poll2 = client.get(f"/api/trials/{trial_id2}").json()
            if poll2["status"] != "RUNNING":
                break
            time.sleep(0.05)

        logs_resp2 = client.get(f"/api/trials/{trial_id2}/logs").json()
        assert logs_resp2["trial"]["status"] == "FAILED"
        assert logs_resp2["trial"]["interrupted"] is True
        assert "adb transport disconnected" in (logs_resp2["trial"]["failure_reason"] or "")
        assert any(
            entry["level"] == "ERROR" and "真机试跑异常中断" in entry["message"]
            for entry in logs_resp2["logs"]
        )

        # Disk run manifest/result must be finalized as FAILED, never stuck as RUNNING
        runs = client.get("/api/workflows/fail-log-demo/runs").json()["runs"]
        assert runs[0]["status"] == "FAILED"
        assert runs[0]["finished_at"] is not None

        # Trial list returns newest first
        listed = client.get("/api/trials", params={"workflow_id": "fail-log-demo"}).json()["trials"]
        assert [item["trial_id"] for item in listed[:2]] == [trial_id2, trial_id]


def test_studio_trial_sse_streams_live_logs_and_cancel_marks_interrupted(tmp_path, monkeypatch):
    import logging
    import socket

    import httpx
    import uvicorn

    async def exercise():
        app = create_studio_app(tmp_path / "workflows", startup_token="")
        app.state.control_plane.list_devices = AsyncMock(
            return_value=[{"serial": "dev-sse", "state": "device"}],
        )
        wf = app.state.control_plane.create_workflow(
            "sse-log-demo",
            steps=[{"action_type": "wait", "duration": 1, "pre_state": {}}],
        )

        started_evt = asyncio.Event()

        async def slow_replay(self, macro):
            logging.getLogger("mobilerun.macro.replay").info("▶️ Step 1/1 · live progress ping")
            started_evt.set()
            await asyncio.sleep(30)
            raise AssertionError("should have been cancelled")

        monkeypatch.setattr(MacroPlayer, "replay_macro_result", slow_replay)

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(5):
                    while not server.started:
                        await asyncio.sleep(0.025)
                base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
                async with httpx.AsyncClient(base_url=base_url) as client:
                    async with client.stream("GET", "/api/events") as stream:
                        lines = stream.aiter_lines()
                        assert await anext(lines) == "event: ready"

                        resp = await client.post(
                            "/api/workflows/sse-log-demo/versions/1/trial",
                            json={"device": "dev-sse", "confirm": True, "revision": wf["revision"]},
                        )
                        assert resp.status_code == 202
                        trial_id = resp.json()["trial_id"]

                        await asyncio.wait_for(started_evt.wait(), timeout=3)

                        # Read SSE until we observe the live trial_log event
                        seen_live_log = False
                        current_event = ""
                        async with asyncio.timeout(4):
                            async for line in lines:
                                if line.startswith("event: "):
                                    current_event = line[7:].strip()
                                elif line.startswith("data: ") and current_event == "trial_log":
                                    payload = json.loads(line[6:])
                                    if "live progress ping" in payload.get("message", ""):
                                        seen_live_log = True
                                        break
                        assert seen_live_log

                        # Unconfirmed cancel must be rejected by human gate
                        denied = await client.post(f"/api/trials/{trial_id}/cancel", json={})
                        assert denied.status_code == 403

                        # Confirmed cancel interrupts the trial and emits trial_finished
                        cancelled = await client.post(
                            f"/api/trials/{trial_id}/cancel", json={"confirm": True}
                        )
                        assert cancelled.status_code == 200
                        assert cancelled.json()["cancelling"] is True

                        finished_payload = None
                        async with asyncio.timeout(4):
                            async for line in lines:
                                if line.startswith("event: "):
                                    current_event = line[7:].strip()
                                elif line.startswith("data: ") and current_event == "trial_finished":
                                    finished_payload = json.loads(line[6:])
                                    if finished_payload.get("trial_id") == trial_id:
                                        break
                        assert finished_payload is not None
                        assert finished_payload["status"] == "INTERRUPTED"
                        assert finished_payload["interrupted"] is True

                        logs_after = (await client.get(f"/api/trials/{trial_id}/logs")).json()
                        assert any("真机试跑中断" in e["message"] for e in logs_after["logs"])

                        # Run record on disk must be marked CANCELLED (not stuck RUNNING)
                        runs = (await client.get("/api/workflows/sse-log-demo/runs")).json()["runs"]
                        assert runs[0]["status"] == "CANCELLED"
            finally:
                server.should_exit = True
                await serving

    asyncio.run(exercise())


def test_studio_generic_trial_profiles_and_params(tmp_path):
    import time

    import yaml

    profiles_file = tmp_path / "profiles.yaml"
    profiles_file.write_text(
        yaml.safe_dump(
            {
                "brokers": {
                    "broker_a": {
                        "broker_name": "AlphaBroker",
                        "password_secret_id": "secret_ref_alpha_only_on_server",
                        "stock_code": "000001",
                        "quantity": "100",
                        "cancelled_statuses": "全部撤单",
                        "target_texts": "000001",
                    }
                }
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    app = create_studio_app(
        tmp_path / "workflows",
        startup_token="",
        profiles_path=profiles_file,
    )
    cp = app.state.control_plane
    cp.list_devices = AsyncMock(return_value=[{"serial": "dev-trial-1", "state": "device"}])

    # 1) Staged broker workflow with high-risk step (like broker-morning-place / cancel)
    place_wf = cp.create_workflow(
        "broker-stage-place",
        name="Staged Place Demo",
        capabilities=["broker_inspection"],
        steps=[
            {
                "action_type": "ensure_broker_session",
                "broker_name": "{{broker_name}}",
                "secret_id": "{{password_secret_id}}",
                "pre_state": {},
            },
            {
                "action_type": "input_text",
                "text": "{{stock_code}}",
                "pre_state": {},
            },
            {
                "action_type": "input_text",
                "text": "{{quantity}}",
                "pre_state": {},
            },
            {
                "action_type": "tap",
                "x": 100,
                "y": 100,
                "risk": "high",
                "label": "确认买入",
                "pre_state": {},
            },
        ],
    )
    assert place_wf["trial_spec"]["profile_source"] == "broker_profiles"
    params_by_name = {p["name"]: p for p in place_wf["trial_spec"]["parameters"]}
    assert list(params_by_name.keys()) == [
        "broker_name",
        "password_secret_id",
        "stock_code",
        "quantity",
    ]
    assert params_by_name["password_secret_id"]["sensitive"] is True
    assert params_by_name["quantity"]["label"] == "委托数量"
    assert "股数" in params_by_name["quantity"]["description"]
    assert params_by_name["stock_code"]["label"] == "证券代码"

    # Generic workflow: schema label/description takes precedence, ad-hoc var gets step-context remark
    custom_wf = cp.create_workflow(
        "custom-param-hints",
        name="Custom Param Hints Demo",
        parameters={
            "coupon_code": {
                "label": "优惠券码",
                "description": "结算页输入的活动兑换码",
                "required": True,
            }
        },
        steps=[
            {
                "action_type": "input_text",
                "label": "输入优惠券",
                "text": "{{coupon_code}}",
                "pre_state": {},
            },
            {
                "action_type": "input_text",
                "label": "输入收件人手机号",
                "text": "{{receiver_phone}}",
                "pre_state": {},
            },
        ],
    )
    custom_params = {p["name"]: p for p in custom_wf["trial_spec"]["parameters"]}
    assert custom_params["coupon_code"]["label"] == "优惠券码"
    assert custom_params["coupon_code"]["description"] == "结算页输入的活动兑换码"
    assert custom_params["receiver_phone"]["label"] == ""
    assert "步骤 #2" in custom_params["receiver_phone"]["description"]
    assert "输入收件人手机号" in custom_params["receiver_phone"]["description"]

    # 2) Read-only broker workflow (like broker-morning-verify)
    verify_wf = cp.create_workflow(
        "broker-stage-verify",
        name="Staged Verify Demo",
        capabilities=["broker_inspection"],
        steps=[
            {
                "action_type": "ensure_broker_session",
                "broker_name": "{{broker_name}}",
                "secret_id": "{{password_secret_id}}",
                "pre_state": {},
            },
            {
                "action_type": "verify_order_status",
                "phase": "cancelled",
                "status_texts": "{{cancelled_statuses}}",
                "target_texts": "{{target_texts}}",
                "pre_state": {},
            },
        ],
    )
    assert verify_wf["trial_spec"]["profile_source"] == "broker_profiles"

    # Paper trading uses the broker guards but logs in to no broker, so there is none to choose
    paper_wf = cp.create_workflow(
        "paper-trade",
        name="Paper Trade Demo",
        capabilities=["broker_inspection"],
        steps=[{"action_type": "input_text", "text": "600000", "pre_state": {}}],
    )
    assert paper_wf["trial_spec"] == {"profile_source": None, "parameters": []}

    recorded_calls: list[dict] = []

    async def fake_run(wf_id, **kwargs):
        from mobilerun.macro.contracts import RunResult

        recorded_calls.append({"wf_id": wf_id, **kwargs})
        return RunResult(status="MACRO_SUCCESS", steps_completed=1, total_steps=1)

    cp.registry.run = AsyncMock(side_effect=fake_run)

    with TestClient(app) as client:
        # /api/trial-profiles exposes safe fields and never leaks secret values
        prof_resp = client.get("/api/trial-profiles")
        assert prof_resp.status_code == 200
        brokers = prof_resp.json()["sources"]["broker_profiles"]
        assert len(brokers) == 1
        assert brokers[0]["id"] == "broker_a"
        assert brokers[0]["label"] == "AlphaBroker"
        assert "password_secret_id" not in brokers[0]["params"]
        assert "secret_ref_alpha_only_on_server" not in prof_resp.text
        assert "password_secret_id" in brokers[0]["provided_keys"]

        # Rejects when required template params are missing
        r_missing = client.post(
            "/api/workflows/broker-stage-place/versions/1/trial",
            json={
                "device": "dev-trial-1",
                "revision": place_wf["revision"],
            },
        )
        assert r_missing.status_code == 400
        assert r_missing.json()["error"] == "PARAMS_REQUIRED"

        # Launches directly with profile + optional param override (no second confirmation needed)
        r_place = client.post(
            "/api/workflows/broker-stage-place/versions/1/trial",
            json={
                "device": "dev-trial-1",
                "revision": place_wf["revision"],
                "profile_source": "broker_profiles",
                "profile_id": "broker_a",
                "params": {"stock_code": "510300", "password_secret_id": ""},
            },
        )
        assert r_place.status_code == 202
        t_place = r_place.json()
        assert t_place["profile_id"] == "broker_a"
        assert t_place["profile_label"] == "AlphaBroker (broker_a)"

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if client.get(f"/api/trials/{t_place['trial_id']}").json()["status"] != "RUNNING":
                break
            time.sleep(0.02)

        assert len(recorded_calls) == 1
        call_place = recorded_calls[0]
        assert call_place["params"]["broker_name"] == "AlphaBroker"
        assert call_place["params"]["password_secret_id"] == "secret_ref_alpha_only_on_server"
        assert call_place["params"]["stock_code"] == "510300"

        # Verify stage also runs directly with profile_id
        r_verify = client.post(
            "/api/workflows/broker-stage-verify/versions/1/trial",
            json={
                "device": "dev-trial-1",
                "revision": verify_wf["revision"],
                "profile_id": "broker_a",
            },
        )
        assert r_verify.status_code == 202
        t_verify = r_verify.json()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if client.get(f"/api/trials/{t_verify['trial_id']}").json()["status"] != "RUNNING":
                break
            time.sleep(0.02)

        assert len(recorded_calls) == 2
        assert recorded_calls[1]["wf_id"] == "broker-stage-verify"
        assert recorded_calls[1]["params"]["cancelled_statuses"] == "全部撤单"



def test_diff_lists_only_the_policy_values_that_changed(tmp_path):
    client = TestClient(create_studio_app(tmp_path / "workflows", startup_token=""))
    created = client.post("/api/workflows", json={"id": "demo", "template": "logistics_demo"}).json()
    patched = client.post(
        "/api/workflows/demo/versions/1/patch",
        json={
            "revision": created["revision"],
            "operations": [{"op": "update_metadata", "fields": {"policy": {"delay_between_actions": 0.5}}}],
        },
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["diff"]["summary_lines"] == ["执行策略：delay_between_actions None → 0.5"]


def test_studio_trial_defaults_divergence_from_workflow_policy(tmp_path):
    import time
    from mobilerun.macro.contracts import RunResult

    app = create_studio_app(tmp_path / "workflows", startup_token="")
    registry = app.state.control_plane.registry
    app.state.control_plane.list_devices = AsyncMock(
        return_value=[{"serial": "dev-1", "state": "device"}],
    )
    registry.run = AsyncMock(return_value=RunResult(status="MACRO_SUCCESS"))
    with TestClient(app) as client:
        created = client.post(
            "/api/workflows",
            json={"id": "recover-demo", "steps": [{"action_type": "wait", "duration": 0.1, "pre_state": {}}]},
        ).json()
        patched = client.post(
            "/api/workflows/recover-demo/versions/1/patch",
            json={
                "revision": created["revision"],
                "operations": [
                    {"op": "update_metadata", "fields": {"policy": {"on_divergence": "recover"}}}
                ],
            },
        )
        assert patched.status_code == 200, patched.text
        detail = client.get("/api/workflows/recover-demo").json()
        started = client.post(
            "/api/workflows/recover-demo/versions/1/trial",
            json={"device": "dev-1", "revision": detail["revision"]},
        )
        assert started.status_code == 202, started.text
        trial_id = started.json()["trial_id"]
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if client.get(f"/api/trials/{trial_id}").json()["status"] != "RUNNING":
                break
            time.sleep(0.02)
        assert registry.run.await_args.kwargs["on_divergence"] == "recover"
        assert started.json()["on_divergence"] == "recover"


def test_model_shown_in_studio_is_the_one_the_assistant_uses(tmp_path, monkeypatch):
    profiles = {"manager": SimpleNamespace(model="other"), "fast_agent": SimpleNamespace(model="drafting-model")}
    monkeypatch.setattr(
        "mobilerun.workflow.studio_agent.ConfigLoader.load", lambda _path: SimpleNamespace(llm_profiles=profiles)
    )

    def shown(**options):
        app = create_studio_app(tmp_path / "workflows", startup_token="", **options)
        return TestClient(app).get("/api/workflows").json()["agent_model"]

    assert shown() == "drafting-model"
    assert shown(provider="OpenAILike", model="picked") == "picked"


def test_run_list_names_the_broker_and_no_other_parameter(tmp_path):
    runs = tmp_path / "inspection/runs/2026-04-08"
    for run_id, params in (
        ("2026-04-08_00-01-00_paper", {}),
        ("2026-04-08_00-02-00_broker", {"broker_name": "AlphaBroker", "password_secret_id": "ref-1"}),
    ):
        (runs / run_id).mkdir(parents=True)
        (runs / run_id / "manifest.json").write_text(json.dumps({"run_id": run_id, "parameters": params}))

    rows = WorkflowControlPlane(tmp_path).list_runs("inspection")

    assert [row["broker_name"] for row in rows] == ["AlphaBroker", None]
    assert "ref-1" not in json.dumps(rows)

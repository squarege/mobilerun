"""The app refuses an order for lack of cash: the AI lowers the quantity, the macro orders again."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from mobilerun.capabilities import resolve_capabilities
from mobilerun.macro.action_spec import recovery_actions
from mobilerun.macro.replay import MacroPlayer
from mobilerun.workflow.audit_report import build_audit_row
from mobilerun.workflow.control_plane import WorkflowControlPlane

PKG = "com.hexin.plat.android"
REFUSAL = (
    "当前账户888****881可用资金不足 ,还差0.430元 "
    "报错：可用资金不足，请检查委托数量是否超限，也可点击转入资金可前往银证转帐。"
)
BOXES = {
    "price": (336, 586, 607, 691), "quantity": (152, 759, 607, 864), "买入": (864, 2073, 1080, 2337),
    "取消": (132, 1465, 539, 1593), "ok": (541, 1465, 948, 1593), "转入资金": (541, 1300, 948, 1400),
}


def _node(text, box, rid="", cls="TextView"):
    left, top, right, bottom = box
    return {
        "text": text,
        "resource_id": f"{PKG}:id/{rid}" if rid else "",
        "class": cls,
        "bounds": {
            "left": left, "top": top, "right": right, "bottom": bottom,
            "center_x": (left + right) // 2, "center_y": (top + bottom) // 2,
        },
    }


class Phone:
    """The buy form and its dialogs. It refuses what the account cannot pay, at 买入 or at 确认买入."""

    platform = "android"

    def __init__(self, cash_for, refuses_at="确认买入", shows=None, buttons=("取消", "转入资金"),
                 price_after_refusal="5.000", confirms=True):
        self.cash_for, self.refuses_at, self.buttons = cash_for, refuses_at, buttons
        self.shows = shows or f"可买{cash_for}股"
        self.price_after_refusal, self.confirms = price_after_refusal, confirms
        self.price, self.quantity, self.screen = "5.000", "300", "form"
        self.accepted, self.refused, self.taps, self.focus = [], [], [], None

    def _nodes(self):
        if self.screen == "refusal":
            return [_node(REFUSAL, (132, 900, 948, 1250), "prompt_content"),
                    *(_node(text, BOXES[text], cls="Button") for text in self.buttons)]
        if self.screen == "confirm":
            return [_node("委托买入确认", (132, 800, 948, 900), "dialog_title"),
                    _node(self.quantity, (400, 1100, 900, 1160), "number_value"),
                    _node("取消", BOXES["取消"], "cancel_btn", "Button"),
                    _node("确认买入", BOXES["ok"], "ok_btn", "Button")]
        if self.screen == "result":
            return [_node("委托已提交，合同号为：122", (132, 900, 948, 1250), "prompt_content"),
                    _node("确定", BOXES["ok"], "ok_btn", "Button")]
        return [
            _node("159966", (47, 458, 323, 563), "auto_stockcode", "EditText"),
            _node(self.price, BOXES["price"], cls="EditText"),
            _node("5.000", (700, 586, 900, 691), "dietingprice"),
            _node(self.quantity, BOXES["quantity"], cls="EditText"),
            _node(self.shows, (47, 872, 712, 915), "couldbuy"),
            _node("买入", BOXES["买入"], "keyboard_key_imeaction", "Button"),
        ]

    async def get_ui_tree(self):
        return {"phone_state": {"package": PKG}, "nodes": self._nodes()}

    async def tap(self, x, y):
        hit = next((n for n in self._nodes() if (n["bounds"]["center_x"], n["bounds"]["center_y"]) == (x, y)), None)
        assert hit, f"tapped nothing at {x},{y} on {self.screen}"
        self.focus = hit["bounds"]
        self.taps.append(hit["text"])
        if hit["text"] not in {"买入", "确认买入", "取消", "确定"}:
            return
        if hit["text"] == self.refuses_at and int(self.quantity) > self.cash_for:
            self.refused.append(self.quantity)
            self.screen, self.price = "refusal", self.price_after_refusal
        elif hit["text"] == "买入":
            self.screen = "confirm"
        elif hit["text"] == "确认买入":
            self.accepted.append(self.quantity)
            self.screen = "result" if self.confirms else "form"
        else:
            self.screen = "form"

    async def press_button(self, button):
        assert button == "back"
        self.taps.append("back")
        self.screen = "form"

    async def input_text(self, text, clear=False):
        assert self.focus == self._nodes()[3]["bounds"], "typed outside the quantity box"
        self.quantity = text

    async def screenshot(self):
        return b"png"


class Model:
    def __init__(self, *replies):
        self.replies, self.prompts = list(replies), []

    async def achat(self, messages):
        self.prompts.append(messages[0].blocks[0].text)
        content = json.dumps(self.replies.pop(0), ensure_ascii=False)
        return SimpleNamespace(message=SimpleNamespace(content=content))


def _tap(rid, text, **extra):
    return {"action_type": "tap_selector", "selector": {"resource_id": f"{PKG}:id/{rid}", "text": text},
            "pre_state": {"phone_state": {"package": PKG}}, **extra}


def _check(expect_text):
    return {"action_type": "verify_order_funds", "quantity": "300", "expect_text": expect_text,
            "status_wait_seconds": 0, "pre_state": {
                "phone_state": {"package": PKG},
                "nodes": [{"resource_id": f"{PKG}:id/keyboard_key_imeaction", "text": "买入"}]}}


ACTIONS = [
    _tap("keyboard_key_imeaction", "买入", risk="high"),
    _check("确认买入"),
    _tap("ok_btn", "确认买入", risk="high"),
    _check("确定"),
    _tap("ok_btn", "确定"),
]
CLOSE = {"action": "close_funds_popup", "reason": "应用提示可用资金不足，先回到买入页"}
HUMAN = {"action": "needs_human", "reason": "停下"}


def _lower(quantity, reason="现金只够 200 股"):
    return {"action": "set_order_quantity", "quantity": quantity, "reason": reason}


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda *_: sleep(0))


def _run(tmp_path, phone, *replies, on_mismatch="recover"):
    run_dir = tmp_path / "wf" / "runs" / "r1"
    player = MacroPlayer(
        on_mismatch=on_mismatch, state_timeout=0, delay_between_actions=0, max_recoveries=5,
        journal_path=str(run_dir / "journal.jsonl"), artifacts_dir=str(run_dir / "artifacts"),
        action_set=resolve_capabilities(["broker_inspection"]),
    )
    player.driver = phone
    model = Model(*replies)
    if player.recovery_runner:
        player.recovery_runner.llm = model
    result = asyncio.run(player.replay_macro_result({"macro_schema_version": "2.0", "actions": ACTIONS}))
    (run_dir / "manifest.json").write_text(json.dumps({"run_id": "r1", "workflow_id": "wf"}))
    (run_dir / "result.json").write_text(json.dumps(result.as_dict()))
    return result, model, run_dir


@pytest.mark.parametrize("refuses_at, step_index", [("买入", 1), ("确认买入", 3)])
def test_ai_lowers_the_refused_order_and_the_macro_orders_again_once(tmp_path, refuses_at, step_index):
    phone = Phone(200, refuses_at)
    result, model, run_dir = _run(tmp_path, phone, CLOSE, _lower(100))

    assert result.status == "RECOVERED_AND_RESUMED", result.failure_reason
    assert (phone.refused, phone.accepted) == (["300"], ["100"])
    assert result.llm_calls == 2
    assert "资金不足：当前账户888****881可用资金不足" in model.prompts[0]
    assert "转入资金" not in phone.taps

    steps = WorkflowControlPlane(root=tmp_path).get_run_detail("wf", "r1")["steps"]
    assert steps[step_index]["observed_value"] == "100 股（配置 300 股，可买 200 股）"
    [recovery] = steps[step_index]["recoveries"]
    assert recovery["trigger"].startswith("资金不足：当前账户")
    assert recovery["status"] == "RECOVERED_TO_SAME_STEP"
    assert [e["type"] for e in recovery["events"]] == ["decision", "action", "decision", "action", "verified"]
    assert recovery["events"][2]["reason"] == "现金只够 200 股"

    notes = build_audit_row(run_dir)["notes"]
    assert "委托数量：资金不足，AI 恢复将 300 股调整为 100 股（可买 200 股）" in notes
    assert not any("未形成有效委托" in note for note in notes)


def test_enough_cash_never_calls_the_model(tmp_path):
    phone = Phone(3800)
    result, _, run_dir = _run(tmp_path, phone)
    assert result.status == "MACRO_SUCCESS"
    assert phone.accepted == ["300"]
    assert phone.taps == ["买入", "确认买入", "确定"]
    assert not any("委托数量" in note for note in build_audit_row(run_dir)["notes"])


@pytest.mark.parametrize("phone, replies, accepted", [
    (Phone(3800, confirms=False), [HUMAN], ["300"]),
    (Phone(200, "买入", confirms=False), [CLOSE, _lower(100), HUMAN], ["100"]),
    (Phone(200, "确认买入", confirms=False), [CLOSE, _lower(100), HUMAN], ["100"]),
], ids=["first order", "after a refusal at 买入", "after a refusal at 确认买入"])
def test_an_accepted_order_is_never_placed_twice_when_the_app_stays_silent(tmp_path, phone, replies, accepted):
    result, _, _ = _run(tmp_path, phone, *replies)
    assert not result.success
    assert phone.accepted == accepted


@pytest.mark.parametrize("closed", [False, True], ids=["popup open", "popup closed"])
@pytest.mark.parametrize("bad", [
    _lower(50), _lower(150), _lower(300), _lower(400), _lower("abc"),
    {"action": "tap", "x": 972, "y": 2205, "reason": "直接买入"},
    {"action": "tap_selector", "selector": {"text": "买入"}, "reason": "直接买入"},
    {"action": "done", "completed_step": True, "reason": "已处理"},
    {"action": "done", "reason": "已处理"},
])
def test_guard_refuses_everything_but_a_valid_lower_quantity(tmp_path, bad, closed):
    phone = Phone(200)
    result, model, _ = _run(tmp_path, phone, *([CLOSE] if closed else []), bad, HUMAN)
    assert not result.success
    assert phone.accepted == [] and phone.refused == ["300"]
    assert phone.quantity == "300"
    assert len(model.prompts) == 2 + closed


@pytest.mark.parametrize("shows, reply", [
    # Fees can make the broker refuse what the page still calls affordable.
    ("可买400股", _lower(300)), ("可买400股", {"action": "done", "reason": "已处理"}), ("可买100股", _lower(200)),
])
def test_the_refused_quantity_is_never_kept_and_the_page_limit_holds(tmp_path, shows, reply):
    phone = Phone(200, shows=shows)
    result, model, _ = _run(tmp_path, phone, CLOSE, reply, HUMAN)
    assert not result.success
    assert phone.taps == ["买入", "确认买入", "取消"]
    assert phone.refused == ["300"] and phone.accepted == []
    assert len(model.prompts) == 3


@pytest.mark.parametrize("phone", [
    Phone(0), Phone(200, shows="可买-"), Phone(200, price_after_refusal="6.100"),
], ids=["cannot pay 100", "shortage unreadable", "price is no longer limit-down"])
def test_no_order_when_the_form_does_not_allow_a_safe_one(tmp_path, phone):
    result, _, run_dir = _run(tmp_path, phone, CLOSE, _lower(100), HUMAN)
    assert not result.success
    assert phone.accepted == [] and phone.refused == ["300"]
    [note] = build_audit_row(run_dir)["notes"][:1]
    assert note.startswith("下单失败：可用资金不足（还差0.430元），未形成有效委托")


def test_a_second_refusal_stops_the_run(tmp_path):
    phone = Phone(100, shows="可买200股")
    result, _, _ = _run(tmp_path, phone, CLOSE, _lower(200))
    assert not result.success
    assert (phone.refused, phone.accepted) == (["300", "200"], [])
    assert result.failure_reason.startswith("资金不足：")


def test_a_popup_without_a_dismiss_button_is_closed_with_back(tmp_path):
    phone = Phone(200, buttons=("转入资金",))
    _run(tmp_path, phone, CLOSE, _lower(100))
    assert "back" in phone.taps and "转入资金" not in phone.taps
    assert phone.accepted == ["100"]


def test_without_recovery_the_refusal_is_the_failure_reason(tmp_path):
    phone = Phone(200)
    result, _, _ = _run(tmp_path, phone, on_mismatch="stop")
    assert not result.success
    assert result.failure_reason.startswith("资金不足：")
    assert phone.accepted == []


def test_order_tools_are_offered_only_for_their_own_step():
    specs = resolve_capabilities(["broker_inspection"]).actions
    tools = {"close_funds_popup", "set_order_quantity"}
    assert set(recovery_actions(specs, "verify_order_funds")) == {"inspect", *tools}
    assert not tools & set(recovery_actions(specs, "tap"))
    assert not tools & set(recovery_actions(specs))

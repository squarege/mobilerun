"""App-specific recovery knowledge and verification for broker inspection."""

from mobilerun.macro.action_spec import RecoveryRules
from mobilerun.macro.matcher import compare_states
from mobilerun.macro.state import usable_tap_target

TARGET_PACKAGE = "com.hexin.plat.android"

# 业务页面语义表：让恢复模型能读懂界面签名，而不是只面对裸节点 dump。
# 这是从真实运行教训里记录下来的页面知识（broker-daily-inspection）。
_KNOWN_PAGES = (
    "Known page signatures for this app:\n"
    "- title+交易 (bottom tab) = app home / trading tab root\n"
    "- sales_list / tv_wt_qs_list_item_label_title + search box (salse_serch)"
    " = full-page BROKER SELECTION list shown when trading tab is opened"
    " without a broker session for the day; rows are broker names to pick"
    " for login\n"
    "- wt_multi_data_item_qs_name / txt_qsname = already-added account list"
    " rows\n"
    "- weituo_edit_trade_password / weituo_btn_login = broker login page"
    " (trade password)\n"
    "- page_title_view / qs_name_text showing the broker name = broker"
    " trading home (session ok)\n"
    "- menu_holdings_text 持仓 = broker trading page menus\n"
    "- 可用资金不足 popup = the app refused the order for lack of cash; no order"
    " exists. close_funds_popup() dismisses it and shows the buy form again\n"
    "- couldbuy 可买N股 = buy form; N is the most shares the account can afford"
    " at the entered price, dietingprice is the limit-down price used\n"
    "- set_order_quantity(quantity) lowers the quantity on that form: a"
    " multiple of 100, at least 100, at most N. 100 is the safe default for an"
    " inspection order; explain the choice with the numbers on screen. The"
    " macro then places the order again. If N is below 100, return needs_human\n"
)


def _session_ready(ctx, action, next_action, state):
    """Recognize a live target session, not a matching name on an account card."""
    package = TARGET_PACKAGE
    if (state.get("phone_state") or {}).get("package") != package:
        return False
    prefix = f"{package}:id/"
    nodes = state.get("nodes", [])
    ids = {node.get("resource_id") for node in nodes}
    blockers = {
        "txt_qsname",
        "wt_multi_data_item_qs_name",
        "sales_list",
        "tv_wt_qs_list_item_label_title",
        "sales_item_text",
        "weituo_edit_trade_password",
        "weituo_btn_login",
        "weituo_edit_account",
        "ok_btn",
    }
    if ids.intersection(prefix + name for name in blockers):
        return False
    broker = str(action.get("broker_name") or "").strip()
    layouts = {
        prefix + "qs_name_text": ("account_text", "menu_holdings_text"),
        prefix + "page_title_view": ("account_info_view", "btn"),
    }
    titles = [node for node in nodes if node.get("resource_id") in layouts]
    if len(titles) != 1 or not broker or str(titles[0].get("text") or "").strip() != broker:
        return False
    account_id, holdings_id = layouts[titles[0]["resource_id"]]
    if prefix + account_id not in ids:
        return False
    holdings = [
        node
        for node in nodes
        if node.get("resource_id") == prefix + holdings_id and node.get("text") == "持仓"
    ]
    if len(holdings) != 1 or not usable_tap_target(holdings[0]):
        return False
    if next_action:
        expected = next_action.get("pre_state")
        if expected and not compare_states(expected, state, ctx.state_threshold).matches:
            return False
        if next_action.get("action_type", next_action.get("type")) == "tap_selector":
            selector = next_action.get("selector") or {}
            matches = [
                node
                for node in nodes
                if selector and all(node.get(key) == value for key, value in selector.items())
            ]
            if len(matches) != 1 or not usable_tap_target(matches[0]):
                return False
    return True


def verify_session(ctx, action, next_action, state):
    ready = _session_ready(ctx, action, next_action, state)
    return ready, (
        "target broker session and replay entry verified"
        if ready
        else "broker session or replay entry not verified"
    )


def record_session(ctx, action):
    ctx.journal.append(
        "broker_session", broker_name=action["broker_name"], selected=True, source="recovery_rejoin"
    )


def known_overlay_action(state):
    """Close only a narrowly identified ad/web overlay control.

    This is intentionally deterministic and conservative: a popup marker
    must be present and exactly one small, unlabeled, centered bottom
    control may exist. Ambiguous controls are never clicked.
    """
    nodes = state.get("nodes", [])
    texts = [str(node.get("text") or "") for node in nodes]
    account_overlay = any(
        "在线开户" in text or "已有交易账户" in text or "直接登录" in text for text in texts
    )
    if account_overlay:
        return {"action_type": "back"}

    # Transient network-error dialog (e.g. "请求失败，请稍后再试"): retrying a
    # failed page load is an idempotent navigation fix, not a business side
    # effect. Only tap a uniquely labeled retry/confirm control.
    request_failure = any("请求失败" in text for text in texts)
    if request_failure:
        candidates = [
            node
            for node in nodes
            if str(node.get("text") or "") in {"重试", "确定", "好", "知道了"}
        ]
        if len(candidates) == 1:
            bounds = candidates[0].get("bounds") or {}
            if "center_x" in bounds and "center_y" in bounds:
                return {"action_type": "tap", "x": bounds["center_x"], "y": bounds["center_y"]}
        # No unique retry control: dismiss with back so the guarded step
        # can re-observe the underlying page.
        return {"action_type": "back"}

    has_overlay = any(
        "pop-layer" in str(node.get("resource_id") or "") or node.get("text") == "pop页面属性"
        for node in nodes
    )
    if not has_overlay:
        return None
    if "不再展示" in texts:
        # Campaign card: its ✕ is the only small image, above the card's right corner.
        crosses = [
            bounds
            for node in nodes
            if node.get("class") in {"Image", "android.widget.Image"}
            and 0 < (bounds := node.get("bounds") or {}).get("right", 0) - bounds.get("left", 0) <= 160
            and 0 < bounds.get("bottom", 0) - bounds.get("top", 0) <= 160
        ]
        if len(crosses) != 1:
            return None
        return {"action_type": "tap", "x": crosses[0]["center_x"], "y": crosses[0]["center_y"]}
    screen = state.get("screen") or {}
    width = float(screen.get("width") or 1080)
    height = float(screen.get("height") or 2400)
    candidates = []
    for node in nodes:
        bounds = node.get("bounds") or {}
        if node.get("text") or node.get("resource_id") or node.get("content_description"):
            continue
        if node.get("class") not in {"View", "android.view.View"}:
            continue
        try:
            node_width = bounds["right"] - bounds["left"]
            node_height = bounds["bottom"] - bounds["top"]
            center_x = bounds["center_x"]
            center_y = bounds["center_y"]
        except (KeyError, TypeError):
            continue
        if (
            45 <= node_width <= 160
            and 45 <= node_height <= 160
            and abs(center_x - width / 2) <= width * 0.12
            and height * 0.65 <= center_y <= height * 0.85
        ):
            candidates.append(node)
    if len(candidates) != 1:
        return None
    bounds = candidates[0]["bounds"]
    return {"action_type": "tap", "x": bounds["center_x"], "y": bounds["center_y"]}


RECOVERY_RULES = RecoveryRules(TARGET_PACKAGE, _KNOWN_PAGES, known_overlay_action)

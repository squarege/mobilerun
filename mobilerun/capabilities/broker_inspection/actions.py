"""Business actions for broker inspection, behind the generic replay interface."""

import asyncio
import json
import logging
import re
import time
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, Optional

from mobilerun.macro.state import recovery_page_markers

logger = logging.getLogger(__name__)


def _status_matches(text: str, candidate: str, mode: str) -> bool:
    """Match status text, allowing only the content inside parentheses to vary."""
    normalized_text = text.replace("（", "(").replace("）", ")")
    normalized_candidate = candidate.replace("（", "(").replace("）", ")")
    if "(*)" not in normalized_candidate:
        return (
            normalized_candidate in normalized_text
            if mode == "contains"
            else normalized_candidate == normalized_text
        )
    prefix, suffix = normalized_candidate.split("(*)", 1)
    pattern = re.escape(prefix) + r"\([^()]+\)" + re.escape(suffix)
    if mode == "contains":
        return re.search(pattern, normalized_text) is not None
    return re.fullmatch(pattern, normalized_text) is not None


# 券商行：已添加账户列表（wt_multi_data_item_qs_name / txt_qsname；查询页的切换弹层用
# item_yybname）和全页券商选择列表（tv_wt_qs_list_item_label_title / sales_item_text，
# 当天未登录过券商时点交易弹出）。
_BROKER_ROW_IDS = frozenset(
    {
        "com.hexin.plat.android:id/wt_multi_data_item_qs_name",
        "com.hexin.plat.android:id/txt_qsname",
        "com.hexin.plat.android:id/item_yybname",
        "com.hexin.plat.android:id/tv_wt_qs_list_item_label_title",
        "com.hexin.plat.android:id/sales_item_text",
    }
)


def _broker_nodes(state: Dict[str, Any], broker_name: str) -> list[Dict[str, Any]]:
    return [
        node
        for node in state.get("nodes", [])
        if str(node.get("text") or "").strip() == broker_name
        and node.get("resource_id") in _BROKER_ROW_IDS
    ]


def _scroll_container_bounds(state: Dict[str, Any]) -> Optional[Dict[str, int]]:
    candidates = []
    for node in state.get("nodes", []):
        resource_id = str(node.get("resource_id") or "").lower()
        class_name = str(node.get("class") or node.get("class_name") or "").lower()
        if not any(
            token in resource_id or token in class_name for token in ("recycler", "scroll", "list")
        ):
            continue
        bounds = node.get("bounds") or {}
        try:
            area = (int(bounds["right"]) - int(bounds["left"])) * (
                int(bounds["bottom"]) - int(bounds["top"])
            )
        except (KeyError, TypeError, ValueError):
            continue
        if area > 0:
            candidates.append((area, bounds))
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])[1]


def _state_fingerprint(state: Dict[str, Any]) -> str:
    values = []
    for node in state.get("nodes", []):
        values.append(
            (
                node.get("text"),
                node.get("resource_id"),
                tuple(sorted((node.get("bounds") or {}).items())),
            )
        )
    return json.dumps(values, ensure_ascii=False, sort_keys=True)


_PREFIX = "com.hexin.plat.android:id/"
_KEEP_ONLINE_POPUP_IDS = frozenset(
    {
        _PREFIX + "tv_keeplogin_time_title",
        _PREFIX + "tv_keeplogin_24h",
        _PREFIX + "tv_keeplogin_3h",
        _PREFIX + "tv_keeplogin_none",
        _PREFIX + "tv_keeplogin_tips",
    }
)
_KEEP_ONLINE_OPTION_IDS = {
    "24h": _PREFIX + "tv_keeplogin_24h",
    "24": _PREFIX + "tv_keeplogin_24h",
    "3h": _PREFIX + "tv_keeplogin_3h",
    "3": _PREFIX + "tv_keeplogin_3h",
    "none": _PREFIX + "tv_keeplogin_none",
    "off": _PREFIX + "tv_keeplogin_none",
    "0": _PREFIX + "tv_keeplogin_none",
    "不保持在线": _PREFIX + "tv_keeplogin_none",
}


def _keep_online_popup_option(current: Dict[str, Any], option_key: Any):
    """Return (option_node, popup_visible) for the stay-online duration sheet."""
    nodes = current.get("nodes", [])
    if not any(node.get("resource_id") in _KEEP_ONLINE_POPUP_IDS for node in nodes):
        return None, False
    normalized = str(option_key or "3h").strip().lower().replace(" ", "")
    option_id = _KEEP_ONLINE_OPTION_IDS.get(normalized, _PREFIX + "tv_keeplogin_3h")
    targets = [node for node in nodes if node.get("resource_id") == option_id]
    if len(targets) == 1:
        bounds = targets[0].get("bounds") or {}
        if bounds.get("center_x") is not None and bounds.get("center_y") is not None:
            return targets[0], True
    return None, True


def _idempotent_cancel_modal_confirm(current: Dict[str, Any]):
    """Find the benign "already cancelled" confirmation modal, if present."""
    nodes = current.get("nodes", [])
    title = next(
        (node for node in nodes if str(node.get("text") or "").strip() == "撤单失败"),
        None,
    )
    if title is None:
        return None, None
    benign = next(
        (
            str(node.get("text") or "").strip()
            for node in nodes
            if "当前订单已经全部撤单" in str(node.get("text") or "")
            or "不支持撤单" in str(node.get("text") or "")
        ),
        None,
    )
    if not benign:
        return None, None
    confirms = [node for node in nodes if str(node.get("text") or "").strip() == "确认"]
    if len(confirms) != 1:
        return None, benign
    bounds = confirms[0].get("bounds") or {}
    if bounds.get("center_x") is None or bounds.get("center_y") is None:
        return None, benign
    return confirms[0], benign


async def ensure_broker_session(ctx, driver, action, current_state) -> bool:
    """Select and log into a broker when needed, while accepting an existing session."""
    broker_name = str(action.get("broker_name") or "").strip()
    if not broker_name:
        return False
    keep_online_option = action.get("keep_online_duration") or "3h"
    keep_login_selected = False
    popup_taps = 0
    cancel_modal_taps = 0

    async def state():
        nonlocal keep_login_selected, popup_taps, cancel_modal_taps
        # Wait for semantic navigation evidence, not just a package name
        # or node count: a splash screen and an ANR also have UI nodes.
        deadline = time.monotonic() + min(
            60.0, max(0.0, float(action.get("session_ready_seconds", 15.0)))
        )
        ready_ids = {
            "com.hexin.plat.android:id/title",
            "com.hexin.plat.android:id/page_title_view",
            "com.hexin.plat.android:id/qs_name",
            "com.hexin.plat.android:id/qs_name_text",
            "com.hexin.plat.android:id/txt_qsname",
            "com.hexin.plat.android:id/wt_multi_data_item_qs_name",
            "com.hexin.plat.android:id/weituo_edit_trade_password",
            "com.hexin.plat.android:id/account_info_view",
            "com.hexin.plat.android:id/account_layout",
            "com.hexin.plat.android:id/right_arrow_image",
            "com.hexin.plat.android:id/arrow_image",
            "com.hexin.plat.android:id/weituo_btn_login",
            "com.hexin.plat.android:id/ok_btn",
            # 全页券商选择列表（当天未登录过券商时点交易弹出，带搜索框）
            "com.hexin.plat.android:id/sales_list",
            "com.hexin.plat.android:id/tv_wt_qs_list_item_label_title",
        }
        empty_streak = 0
        polls = 0
        pokes = 0
        poke_every = max(1, int(action.get("poke_at_poll", 6)))
        max_pokes = max(0, int(action.get("max_foreground_pokes", 3)))
        while True:
            current = await ctx.get_current_state_snapshot()
            nodes = current.get("nodes", [])
            cancel_confirm, cancel_modal_text = _idempotent_cancel_modal_confirm(current)
            if cancel_confirm is not None and cancel_modal_taps < 2:
                bounds = cancel_confirm.get("bounds") or {}
                await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
                cancel_modal_taps += 1
                ctx.journal.append(
                    "cancel_result_modal",
                    broker_name=broker_name,
                    dismissed=True,
                    idempotent_success=True,
                    text=cancel_modal_text,
                )
                await asyncio.sleep(float(action.get("cancel_result_settle_seconds", 0.4)))
                continue
            popup_target, popup_visible = _keep_online_popup_option(current, keep_online_option)
            if popup_visible and popup_target is not None and popup_taps < 2:
                bounds = popup_target.get("bounds") or {}
                await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
                popup_taps += 1
                keep_login_selected = True
                ctx.journal.append(
                    "keep_online_popup",
                    broker_name=broker_name,
                    option=str(keep_online_option),
                    selected=True,
                )
                await asyncio.sleep(float(action.get("keep_online_settle_seconds", 0.3)))
                continue
            ready_hits = sum(1 for node in nodes if node.get("resource_id") in ready_ids)
            if any(
                node.get("resource_id") in ready_ids
                and (
                    node.get("resource_id") != "com.hexin.plat.android:id/title"
                    or str(node.get("text") or "").strip() == "交易"
                )
                for node in nodes
            ):
                return current
            polls += 1
            # A busy app (splash, webview relayout) can stall the live
            # accessibility read, making Portal serve a stale cached
            # snapshot. Foregrounding the target app re-anchors the
            # window so live reads resume; it is idempotent and safe.
            if polls % poke_every == 0 and pokes < max_pokes and ctx.app_package:
                pokes += 1
                device = getattr(driver, "device", None)
                if device is not None:
                    logger.info(
                        "🔜 Readiness stalled %s polls; bringing %s to front",
                        polls,
                        ctx.app_package,
                    )
                    try:
                        await device.shell(f"monkey -p {ctx.app_package} 1")
                    except Exception as exc:
                        logger.debug("foreground poke failed: %s", exc)
                    await asyncio.sleep(float(action.get("poke_settle_seconds", 2.0)))
            # A run of node-less snapshots means the accessibility channel
            # went dark, not that the app moved; fail fast and name it.
            empty_streak = empty_streak + 1 if not nodes else 0
            if empty_streak >= max(1, int(action.get("state_degraded_polls", 4))):
                ctx.journal.append(
                    "broker_session",
                    broker_name=broker_name,
                    selected=False,
                    login_required=False,
                    reason="state_observation_degraded",
                    observed_node_count=len(nodes),
                )
                return {}
            if time.monotonic() >= deadline:
                ctx.journal.append(
                    "broker_session",
                    broker_name=broker_name,
                    selected=False,
                    login_required=False,
                    reason="session_ui_not_ready",
                    observed_node_count=len(nodes),
                    observed_package=(
                        (current.get("phone_state") or {}).get("packageName")
                        or (current.get("phone_state") or {}).get("package")
                    ),
                    ready_node_count=ready_hits,
                )
                return {}
            await asyncio.sleep(max(0.01, float(action.get("session_poll_seconds", 0.5))))

    def nodes_with(current, predicate):
        return [node for node in current.get("nodes", []) if predicate(node)]

    current = await state()
    if not current:
        return False
    title_nodes = nodes_with(
        current,
        lambda node: (
            str(node.get("text") or "").strip() == broker_name
            and node.get("resource_id")
            in {
                "com.hexin.plat.android:id/page_title_view",
                "com.hexin.plat.android:id/qs_name",
                "com.hexin.plat.android:id/qs_name_text",
                # 快速柜台(极速版) panel renders the broker name with this id
                # until the standard account panel finishes loading.
                "com.hexin.plat.android:id/txt_qsname",
            }
        ),
    )
    password_nodes = nodes_with(
        current,
        lambda node: (
            node.get("resource_id") == "com.hexin.plat.android:id/weituo_edit_trade_password"
            or "交易密码" in str(node.get("text") or "")
        ),
    )

    if not title_nodes and not password_nodes:
        transaction_nodes = nodes_with(
            current,
            lambda node: (
                node.get("resource_id") == "com.hexin.plat.android:id/title"
                and str(node.get("text") or "").strip() == "交易"
            ),
        )
        # A broker trade sub-page (e.g. 撤单) already carries the title-bar
        # switcher; switching there keeps that sub-page open for the next broker.
        in_place_switch = bool(
            nodes_with(current, lambda node: node.get("resource_id") == "com.hexin.plat.android:id/page_title_view")
            and nodes_with(current, lambda node: node.get("resource_id") == "com.hexin.plat.android:id/right_arrow_image")
        )
        if len(transaction_nodes) == 1 and not in_place_switch:
            bounds = transaction_nodes[0].get("bounds") or {}
            await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
            await asyncio.sleep(float(action.get("settle_seconds", 1.0)))
            current = await state()
            if not current:
                return False
        account_nodes = nodes_with(
            current,
            lambda node: (
                node.get("resource_id")
                in {
                    "com.hexin.plat.android:id/right_arrow_image",
                    "com.hexin.plat.android:id/arrow_image",
                }
            ),
        )
        if not account_nodes:
            account_nodes = nodes_with(
                current,
                lambda node: (
                    node.get("resource_id") == "com.hexin.plat.android:id/account_info_view"
                ),
            )
        if not account_nodes:
            account_nodes = nodes_with(
                current,
                lambda node: node.get("resource_id") == "com.hexin.plat.android:id/account_layout",
            )
        if len(account_nodes) == 1:
            bounds = account_nodes[0].get("bounds") or {}
            await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
            await asyncio.sleep(float(action.get("settle_seconds", 1.0)))
            current = await state()
            if not current:
                return False
        # Some app versions open directly on the broker list and expose
        # no account_info_view. Continue to the broker card lookup below.

    broker_nodes = _broker_nodes(current, broker_name)
    # A null macro parameter means "use the default", not "disable".
    raw_scrolls = action.get("max_broker_scrolls")
    max_scrolls = max(0, int(raw_scrolls)) if raw_scrolls is not None else 12
    scroll_attempts = 0
    previous_fingerprint = _state_fingerprint(current)
    while not broker_nodes and scroll_attempts < max_scrolls:
        # Never scroll a feed, splash screen or system dialog as though
        # it were the broker list. Require a visible broker-card resource.
        if not any(node.get("resource_id") in _BROKER_ROW_IDS for node in current.get("nodes", [])):
            logger.warning("🔍 broker search: no recognizable list rows; stopping")
            break
        container = _scroll_container_bounds(current)
        bounds = container or {"left": 0, "top": 300, "right": 1080, "bottom": 2200}
        try:
            start_x = int((int(bounds["left"]) + int(bounds["right"])) / 2)
            start_y = max(int(bounds["top"]) + 80, int(bounds["bottom"]) - 180)
            end_y = min(int(bounds["bottom"]) - 80, int(bounds["top"]) + 260)
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("🔍 broker search: unusable container bounds: %s", exc)
            break
        if start_y <= end_y:
            logger.warning(
                "🔍 broker search: container too small to swipe (start %s ≤ end %s); stopping",
                start_y,
                end_y,
            )
            break
        if (
            await driver.swipe(
                start_x, start_y, start_x, end_y, int(action.get("scroll_duration_ms", 500))
            )
            is False
        ):
            logger.warning("🔍 broker search: swipe failed on the driver")
            break
        scroll_attempts += 1
        await asyncio.sleep(float(action.get("scroll_settle_seconds", 0.8)))
        current = await state()
        broker_nodes = _broker_nodes(current, broker_name)
        fingerprint = _state_fingerprint(current)
        ctx.journal.append(
            "broker_search",
            broker_name=broker_name,
            scroll_attempt=scroll_attempts,
            found=bool(broker_nodes),
        )
        if fingerprint == previous_fingerprint:
            break
        previous_fingerprint = fingerprint
    if len(broker_nodes) > 1:
        return False
    login_required = False
    if len(broker_nodes) == 1:
        bounds = broker_nodes[0].get("bounds") or {}
        screen_height = float((current.get("screen") or {}).get("height") or 0)
        center_y = bounds.get("center_y")
        # 贴近屏幕上下边缘的行是半遮挡的：点按无效甚至被当成滑动。
        # 先小幅滑动把目标行挪到屏幕中部，再用新坐标点按。
        if (
            screen_height
            and center_y is not None
            and (center_y > screen_height - 300 or center_y < 300)
        ):
            container = _scroll_container_bounds(current)
            swipe_bounds = container or {
                "left": 0,
                "top": 300,
                "right": 1080,
                "bottom": 2200,
            }
            try:
                swipe_x = int((int(swipe_bounds["left"]) + int(swipe_bounds["right"])) / 2)
                swipe_from = max(int(swipe_bounds["top"]) + 150, int(swipe_bounds["bottom"]) - 400)
                swipe_to = min(int(swipe_bounds["bottom"]) - 150, int(swipe_bounds["top"]) + 500)
            except (KeyError, TypeError, ValueError):
                swipe_x = swipe_from = swipe_to = None
            if swipe_x is not None and swipe_from > swipe_to:
                logger.info(
                    "👆 Broker card %s sits near the screen edge (y=%s); "
                    "nudging the list before tapping",
                    broker_name,
                    center_y,
                )
                await driver.swipe(swipe_x, swipe_from, swipe_x, swipe_to, 400)
                await asyncio.sleep(float(action.get("scroll_settle_seconds", 0.8)))
                current = await state()
                nudged = _broker_nodes(current, broker_name)
                if len(nudged) == 1:
                    broker_nodes = nudged
                    bounds = broker_nodes[0].get("bounds") or {}
        logger.info(
            "🫰 Selecting broker card %s at (%s, %s)",
            broker_name,
            bounds.get("center_x"),
            bounds.get("center_y"),
        )
        await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
        await asyncio.sleep(float(action.get("settle_seconds", 1.0)))
        current = await state()
        # 坐标可能陈旧或注入丢失：卡片点按后仍停在券商选择页时，
        # 用最新快照里的行坐标补点一次。
        re_tapped = False
        if current and any(
            node.get("resource_id") == "com.hexin.plat.android:id/sales_list"
            for node in current.get("nodes", [])
        ):
            fresh = _broker_nodes(current, broker_name)
            if len(fresh) == 1 and not re_tapped:
                re_tapped = True
                fresh_bounds = fresh[0].get("bounds") or {}
                logger.warning(
                    "🔁 Broker card tap did not navigate; re-tapping %s at fresh (%s, %s)",
                    broker_name,
                    fresh_bounds.get("center_x"),
                    fresh_bounds.get("center_y"),
                )
                await driver.tap(int(fresh_bounds["center_x"]), int(fresh_bounds["center_y"]))
                await asyncio.sleep(float(action.get("settle_seconds", 1.0)))
                current = await state()
        password_nodes = nodes_with(
            current,
            lambda node: (
                node.get("resource_id") == "com.hexin.plat.android:id/weituo_edit_trade_password"
                or "交易密码" in str(node.get("text") or "")
            ),
        )

    if password_nodes:
        login_required = True
        secret_id = action.get("secret_id")
        # The sheet can open unfocused (no keyboard): typing would go nowhere and the
        # keep-online box (part of the keyboard panel) would be missing. Focus first.
        field = nodes_with(
            current,
            lambda node: node.get("resource_id") == "com.hexin.plat.android:id/weituo_edit_trade_password",
        )
        if len(field) == 1:
            bounds = field[0].get("bounds") or {}
            await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
            for _ in range(8):
                await asyncio.sleep(0.25)
                current = await state()
                if nodes_with(
                    current,
                    lambda node: node.get("resource_id") == "com.hexin.plat.android:id/keyboard_key_imeaction",
                ):
                    break
        # Keep the session online (3h) so later stages switch brokers without a password.
        unchecked = nodes_with(
            current,
            lambda node: node.get("resource_id") == "com.hexin.plat.android:id/checked_tv"
            and node.get("checked") is False,
        )
        if len(unchecked) == 1 and nodes_with(
            current,
            lambda node: node.get("resource_id") == "com.hexin.plat.android:id/rtv_keeplogin_tips",
        ):
            bounds = unchecked[0].get("bounds") or {}
            await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
            keep_login_selected = True
            await asyncio.sleep(0.3)
            # Newer app builds open a stay-online duration sheet when the box is
            # ticked; state() selects the configured option (3h by default)
            # before we type the password or submit.
            current = await state()
            if not current:
                return False

        async def submit_login() -> Optional[Dict[str, Any]]:
            """Type the secret and tap the single visible login control."""
            secret_value = await ctx.resolve_secret(secret_id)
            if secret_value is None:
                return None
            result = await driver.input_text(secret_value, bool(action.get("clear", False)))
            if result is False:
                return None
            state_now = await state()
            login_nodes = nodes_with(
                state_now,
                lambda node: (
                    node.get("resource_id") == "com.hexin.plat.android:id/weituo_btn_login"
                ),
            )
            if not login_nodes:
                login_nodes = nodes_with(
                    state_now,
                    lambda node: (
                        node.get("resource_id")
                        == "com.hexin.plat.android:id/keyboard_key_imeaction"
                        and str(node.get("text") or "").strip() == "登录"
                    ),
                )
            if len(login_nodes) != 1:
                return None
            bounds = login_nodes[0].get("bounds") or {}
            await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
            await asyncio.sleep(float(action.get("login_settle_seconds", 3.0)))
            return await state()

        current = await submit_login()
        if current is None:
            return False
        # A broker gateway may answer the login with a modal (e.g.
        # 登录超时). Dismiss it and retry the bounded login once; the
        # retry stays a safe session action, never a trade side effect.
        for _ in range(max(0, int(action.get("login_dialog_retries", 1)))):
            dialog_nodes = nodes_with(
                current,
                lambda node: node.get("resource_id") == "com.hexin.plat.android:id/ok_btn",
            )
            if len(dialog_nodes) != 1:
                break
            bounds = dialog_nodes[0].get("bounds") or {}
            await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
            await asyncio.sleep(float(action.get("login_settle_seconds", 3.0)))
            current = await state()
            password_nodes = nodes_with(
                current,
                lambda node: (
                    node.get("resource_id")
                    == "com.hexin.plat.android:id/weituo_edit_trade_password"
                    or "交易密码" in str(node.get("text") or "")
                ),
            )
            if not password_nodes:
                break
            current = await submit_login()
            if current is None:
                return False

    title_nodes = []
    for _ in range(max(1, int(action.get("login_settle_polls", 10)))):
        title_nodes = nodes_with(
            current,
            lambda node: (
                str(node.get("text") or "").strip() == broker_name
                and node.get("resource_id")
                in {
                    "com.hexin.plat.android:id/page_title_view",
                    "com.hexin.plat.android:id/qs_name_text",
                    # 快速柜台(极速版) panel renders the broker name with this
                    # id until the standard account panel finishes loading.
                    "com.hexin.plat.android:id/txt_qsname",
                }
            ),
        )
        if title_nodes:
            break
        if not current:
            # state() timed out; polling a dark channel cannot recover.
            break
        await asyncio.sleep(float(action.get("login_poll_seconds", 0.5)))
        current = await state()
    logged_in = len(title_nodes) == 1
    ctx.journal.append(
        "broker_session",
        broker_name=broker_name,
        selected=logged_in,
        login_required=login_required,
        keep_login_ticked=keep_login_selected,
    )
    return logged_in


def _bounds_top(bounds: Any) -> Optional[int]:
    if not isinstance(bounds, dict):
        return None
    try:
        return int(bounds["top"])
    except (KeyError, TypeError, ValueError):
        return None


def _active_cancel_candidates(state: Dict[str, Any], action: Dict[str, Any]) -> tuple[list, bool]:
    """Return (candidates, page_ok) for the active (cancellable) order section.

    ``candidates`` is the list of cancel-button nodes in the active section
    (the region above the history boundary). ``page_ok`` is True when the snapshot
    looks like the order-list/cancel page (the ``content_top_selector`` header is
    present), which lets an EMPTY candidate list mean "already cancelled" instead
    of "wrong screen". The two are decided independently so the caller can tell
    "nothing to cancel" (0 candidates on a list page) from "not on the list page".
    """
    nodes = state.get("nodes", [])
    history_text = str(action.get("history_header_text") or "其他")
    history_nodes = [node for node in nodes if str(node.get("text") or "") == history_text]
    history_top = None
    if len(history_nodes) == 1:
        history_top = _bounds_top(history_nodes[0].get("bounds"))
    elif not action.get("allow_missing_history_boundary", False):
        return [], False
    top_selector = action.get("content_top_selector") or {"text": "状态"}
    top_nodes = [
        node for node in nodes if all(node.get(key) == value for key, value in top_selector.items())
    ]
    page_ok = len(top_nodes) >= 1
    if len(top_nodes) != 1:
        return [], page_ok
    top_header = top_nodes[0].get("bounds") or {}
    try:
        content_top = int(top_header["bottom"])
    except (KeyError, TypeError, ValueError):
        return [], page_ok
    raw_allowed = action.get("allowed_cancel_texts")
    if isinstance(raw_allowed, str):
        raw_allowed = raw_allowed.split("|")
    allowed_texts = set(
        raw_allowed
        or ["全撤", "撤买", "撤卖", "买入全部撤单", "卖出全部撤单", "买入撤单", "卖出撤单"]
    )
    preferred = str(action.get("cancel_target_text") or "").strip()
    candidates = []
    for node in nodes:
        if str(node.get("text") or "") not in allowed_texts:
            continue
        if preferred and str(node.get("text") or "") != preferred:
            continue
        top = _bounds_top(node.get("bounds"))
        if top is None or top < content_top:
            continue
        if history_top is not None and top >= history_top:
            continue
        candidates.append(node)
    return candidates, page_ok


def active_cancel_target(state: Dict[str, Any], action: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    candidates, _ = _active_cancel_candidates(state, action)
    return candidates[0] if len(candidates) == 1 else None


def money_input_error(action, state) -> Optional[str]:
    points = [*action.get("sources", []), action.get("target") or {}]
    guarded = [point for point in points if point.get("resource_id")]
    if not guarded:
        return None
    expected = action.get("pre_state") or {}
    package = (expected.get("phone_state") or {}).get("package")
    if package and (state.get("phone_state") or {}).get("package") != package:
        return "funds page app context is missing or differs"
    markers = recovery_page_markers(expected)
    if not markers or not markers.issubset(recovery_page_markers(state)):
        return "funds page markers are missing"
    for point in guarded:
        node = _money_node_at_point(state, point)
        if not node or node.get("resource_id") != point["resource_id"]:
            return f"expected amount control not found for {point.get('label', 'funds cell')}"
        amount = re.sub(r"[,_元\s]", "", str(node.get("text") or ""))
        if not re.fullmatch(r"[-+]?\d+(?:\.\d+)?", amount):
            return f"amount not ready for {point.get('label', 'funds cell')}"
    return None


def _money_node_at_point(state: Dict[str, Any], point: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    try:
        x = int(point.get("x"))
        y = int(point.get("y"))
    except (TypeError, ValueError):
        return None
    selected = None
    selected_area = None
    for node in state.get("nodes", []):
        bounds = node.get("bounds") or {}
        try:
            inside = (
                bounds["left"] <= x <= bounds["right"] and bounds["top"] <= y <= bounds["bottom"]
            )
        except (KeyError, TypeError, ValueError):
            continue
        if not inside or not str(node.get("text") or "").strip():
            continue
        area = (bounds["right"] - bounds["left"]) * (bounds["bottom"] - bounds["top"])
        if selected is None or area < selected_area:
            selected = node
            selected_area = area
    return selected


def _parse_money(text: str) -> Decimal:
    cleaned = re.sub(r"[,_元\s]", "", text)
    match = re.search(r"[-+]?\d+(?:\.\d+)?", cleaned)
    if not match:
        raise ValueError(f"no money amount in {text!r}")
    return Decimal(match.group(0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


async def verify_money_sum(player, driver, action, current_state):
    # Code-side arithmetic check for visible money cells. Points
    # identify the smallest text node containing each amount; this
    # avoids depending on a model's numeric reasoning.
    state = current_state or await player.get_current_state_snapshot()
    if reason := money_input_error(action, state):
        logger.warning("Funds inputs are not ready: %s", reason)
        return False
    source_values = []
    source_details = []
    for source in action.get("sources", []):
        node = _money_node_at_point(state, source)
        if node is None:
            raise ValueError(f"money source point matched no text node: {source}")
        value = _parse_money(str(node.get("text") or ""))
        source_values.append(value)
        source_details.append(
            {
                "label": source.get("label"),
                "point": {"x": source.get("x"), "y": source.get("y")},
                "text": node.get("text"),
                "value": float(value),
            }
        )
    target_node = _money_node_at_point(state, action.get("target") or {})
    if target_node is None:
        raise ValueError("money target point matched no text node")
    target_text = str(target_node.get("text") or "")
    target_value = _parse_money(target_text)
    tolerance = max(Decimal("0"), Decimal(str(action.get("tolerance", 0.01))))
    calculated = sum(source_values, Decimal("0.00"))
    difference = calculated - target_value
    verified = abs(difference) <= tolerance
    evidence = {
        "sources": source_details,
        "target_text": target_text,
        "target_value": float(target_value),
        "calculated_value": float(calculated),
        "difference": float(difference),
        "tolerance": float(tolerance),
        "verified": verified,
    }
    player.journal.append(
        "money_verification",
        label=action.get("label", "money sum"),
        **evidence,
    )
    if not verified:
        logger.error(
            "❌ money sum mismatch: %s vs %s (difference %s)",
            calculated,
            target_value,
            difference,
        )
        return bool(action.get("continue_on_mismatch", action.get("record_only", False)))
    logger.info("✅ money sum verified: %s", calculated)
    return True


_LOT = 100
_CONFIRM_BUY = "确认买入"
_FUNDS_REFUSAL = re.compile(r"(?:资金|金额|余额|现金)(?:余额)?\s*不(?:足|够)")


def funds_refusal(state: Dict[str, Any]) -> str:
    """The app's own words when it refuses an order for lack of cash, else an empty string."""
    texts = (" ".join(str(node.get("text") or "").split()) for node in state.get("nodes", []))
    return max(filter(_FUNDS_REFUSAL.search, texts), key=len, default="")


def _order_form(state: Dict[str, Any]) -> tuple[Optional[Dict[str, Any]], int, int, Optional[str]]:
    """Return (quantity field, typed shares, affordable shares, why the form cannot be used)."""
    nodes = state.get("nodes", [])

    def text(name):
        return next((str(n.get("text") or "").strip() for n in nodes if n.get("resource_id") == _PREFIX + name), "")

    labels = [node for node in nodes if node.get("resource_id") == _PREFIX + "couldbuy"]
    top = _bounds_top(labels[0].get("bounds")) if len(labels) == 1 else None
    # Price and quantity have no resource id: they are the two inputs right above the 可买 label.
    fields = sorted(
        (
            node
            for node in nodes
            if top is not None
            and "edittext" in str(node.get("class") or "").lower()
            and (node.get("bounds") or {}).get("center_y", top) < top
        ),
        key=lambda node: node["bounds"]["center_y"],
    )
    if len(fields) < 2:
        return None, 0, 0, "当前不是买入页"
    price, typed = (str(node.get("text") or "").strip() for node in fields[-2:])
    affordable = re.fullmatch(r"可买(\d+)股", text("couldbuy"))
    problem = None
    if not affordable:
        problem = "买入页尚未显示可买数量"
    elif price != text("dietingprice"):
        # An inspection order must never fill, so it is only ever placed at the limit-down price.
        problem = f"委托价 {price} 不是跌停价 {text('dietingprice')}"
    return fields[-1], int(typed) if typed.isdecimal() else 0, int(affordable[1]) if affordable else 0, problem


def lowered_order_error(action, state) -> Optional[str]:
    """Why a refused order may not be placed again from this screen."""
    _, typed, affordable, problem = _order_form(state)
    if problem:
        return problem
    if not _LOT <= typed < int(action["quantity"]):
        return f"委托数量尚未调低，当前 {typed} 股"
    if typed > affordable:
        return f"委托 {typed} 股仍超过可买的 {affordable} 股"
    return None


async def _tap_only(driver, state, name, text):
    [node] = [
        node for node in _nodes_with_text(state, text) if node.get("resource_id") == _PREFIX + name
    ]
    if await driver.tap(int(node["bounds"]["center_x"]), int(node["bounds"]["center_y"])) is False:
        raise RuntimeError(f"tap failed: {text}")


async def _order_answer(player, expected, timeout) -> tuple[Optional[Dict[str, Any]], str]:
    """Wait for the dialog with the expected button, or for the app's refusal."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            state = await player.get_current_state_snapshot()
        except Exception as exc:
            logger.warning("State snapshot failed while waiting for the order dialog: %s", exc)
            state = {}
        if refusal := funds_refusal(state):
            return None, refusal
        if any(n.get("resource_id") == _PREFIX + "ok_btn" for n in _nodes_with_text(state, expected)):
            return state, ""
        if time.monotonic() >= deadline:
            return None, ""
        await asyncio.sleep(0.3)


async def verify_order_funds(player, driver, action, current_state):
    """Stop when the app refuses the order for lack of cash; place it again once it was lowered.

    Anything else on screen is left to the next step. A second order is only possible after an
    explicit refusal seen by this very step, and each refusal allows one.
    """
    expected = str(action["expect_text"]).strip()
    requested = str(action["quantity"]).strip()
    timeout = float(action.get("status_wait_seconds", 10))
    refused, player.refused_order = getattr(player, "refused_order", None), None
    if not requested.isdecimal():
        player.manual_review_reason = f"配置的委托数量无效：{requested}"
        return False

    def record(quantity, affordable=None):
        player.journal.append(
            "order_quantity_verification",
            requested=int(requested), quantity=quantity, affordable=affordable,
        )

    def number(dialog):
        text = next((n.get("text") for n in dialog["nodes"] if n.get("resource_id") == _PREFIX + "number_value"), "")
        return int(text) if str(text).isdecimal() else 0

    if refused is not action:
        dialog, refusal = await _order_answer(player, expected, timeout)
        if dialog and number(dialog):
            record(number(dialog))
    else:
        player.manual_review_reason = "调低委托数量后重新下单未完成，请人工核对委托"
        state = await player.get_current_state_snapshot()
        if reason := lowered_order_error(action, state):
            logger.error("❌ %s", reason)
            return False
        _, lowered, affordable, _ = _order_form(state)
        logger.info("🔁 应用已拒绝原委托，按 %s 股重新下单", lowered)
        await _tap_only(driver, state, "keyboard_key_imeaction", "买入")
        dialog, refusal = await _order_answer(player, _CONFIRM_BUY, timeout)
        if dialog:
            if number(dialog) != lowered:
                logger.error("❌ 确认弹窗的数量 %s 与调低后的 %s 不一致", number(dialog), lowered)
                return False
            record(lowered, affordable)
            if expected != _CONFIRM_BUY:
                await _tap_only(driver, dialog, "ok_btn", _CONFIRM_BUY)
                _, refusal = await _order_answer(player, expected, timeout)
        elif not refusal:
            return False
        player.manual_review_reason = None
    if refusal:
        player.refused_order = action
        player.action_error = f"资金不足：{refusal}"
        logger.error("❌ %s", player.action_error)
    return not refusal


def close_funds_popup_error(action, state) -> Optional[str]:
    return None if funds_refusal(state) else "当前没有资金不足弹窗"


async def close_funds_popup(player, driver, action, current_state):
    """Dismiss the refusal. Buttons that move money or continue the order are never tapped."""
    state = current_state or await player.get_current_state_snapshot()
    dismiss = [n for text in ("取消", "关闭", "我知道了", "知道了", "确定") for n in _nodes_with_text(state, text)]
    if dismiss:
        bounds = dismiss[0]["bounds"]
        await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
        await asyncio.sleep(float(action.get("settle_seconds", 1.0)))
        if not funds_refusal(await player.get_current_state_snapshot()):
            return True
    await driver.press_button("back")
    await asyncio.sleep(float(action.get("settle_seconds", 1.0)))
    return not funds_refusal(await player.get_current_state_snapshot())


def set_order_quantity_error(action, state) -> Optional[str]:
    _, typed, affordable, problem = _order_form(state)
    if problem:
        return problem
    quantity = str(action.get("quantity") or "").strip()
    if not quantity.isdecimal() or int(quantity) < _LOT or int(quantity) % _LOT:
        return f"委托数量必须是 {_LOT} 的整数倍，且不少于 {_LOT} 股"
    if typed and int(quantity) >= typed:
        return f"只能调低委托数量，当前为 {typed} 股"
    if int(quantity) > affordable:
        return f"委托 {quantity} 股仍超过可买的 {affordable} 股"
    return None


async def set_order_quantity(player, driver, action, current_state):
    """Lower the quantity on the buy form. Placing the order stays with the macro."""
    state = current_state or await player.get_current_state_snapshot()
    if reason := set_order_quantity_error(action, state):
        logger.error("❌ %s", reason)
        return False
    bounds = _order_form(state)[0]["bounds"]
    target = {"target_x": bounds["center_x"], "target_y": bounds["center_y"], "clear": True}
    return await player._replay_text_input(
        driver, str(action["quantity"]).strip(), {**action, **target}, state
    )


def observe_order_status(action: dict, state_now: dict) -> tuple[list, list, list, list, list]:
    """Match the existing broker status rule against a single captured UI state."""
    raw_statuses = action.get("status_texts", [])
    if isinstance(raw_statuses, str):
        raw_statuses = raw_statuses.split("|")
    expected = [str(value).strip() for value in raw_statuses if str(value).strip()]
    mode = action.get("match_mode", "contains")
    raw_targets = action.get("target_texts", [])
    if isinstance(raw_targets, str):
        raw_targets = raw_targets.split("|")
    target_texts = [str(value).strip() for value in raw_targets if str(value).strip()]
    target_nodes = []
    if target_texts:
        target_nodes = [
            node
            for node in state_now.get("nodes", [])
            if any(
                _status_matches(str(node.get("text") or "").strip(), target, mode)
                for target in target_texts
            )
        ]
    matches = []
    observed_candidates = []
    phase_keywords = {
        "pending": ("申报", "未报"),
        "cancelled": ("撤单", "已撤", "待撤"),
    }.get(action.get("phase"), ())
    for node in state_now.get("nodes", []):
        text = str(node.get("text") or "").strip()
        if not text:
            continue
        if target_texts and not target_nodes:
            continue
        if target_texts and target_nodes:
            bounds = node.get("bounds") or {}
            try:
                node_center_y = (int(bounds["top"]) + int(bounds["bottom"])) / 2
                in_target_row = any(
                    abs(
                        node_center_y
                        - (
                            (
                                int(target.get("bounds", {}).get("top", 0))
                                + int(target.get("bounds", {}).get("bottom", 0))
                            )
                            / 2
                        )
                    )
                    <= 140
                    for target in target_nodes
                )
            except (TypeError, ValueError):
                in_target_row = False
            if not in_target_row:
                continue
            # Lists are newest-first. An older row for the same
            # instrument must not prove this order's outcome.
            row_centers = [
                (
                    int(target.get("bounds", {}).get("top", 0))
                    + int(target.get("bounds", {}).get("bottom", 0))
                )
                / 2
                for target in target_nodes
            ]
            nearest_row = min(row_centers, key=lambda y: abs(node_center_y - y))
            if nearest_row != min(row_centers):
                continue
        if phase_keywords and any(keyword in text for keyword in phase_keywords):
            observed_candidates.append(text)
        if any(_status_matches(text, candidate, mode) for candidate in expected):
            matches.append(text)
    return expected, target_texts, target_nodes, matches, observed_candidates



async def verify_order_status(player, driver, action, current_state):
    refresh_retries = min(3, max(0, int(action.get("refresh_retries", 1))))
    wait_seconds = min(60.0, max(0.0, float(action.get("status_wait_seconds", 0))))
    deadline = time.monotonic() + wait_seconds
    refreshes = 0
    polls = 0
    state = current_state or await player.get_current_state_snapshot()
    while True:
        expected, target_texts, target_nodes, matches, observed_candidates = observe_order_status(action, state)
        verified = bool(matches)
        if verified:
            break
        player.journal.append(
            "order_status_poll",
            phase=action.get("phase"),
            target_found=bool(target_nodes),
            observed_candidates=sorted(set(observed_candidates)),
            poll=polls,
            refreshes=refreshes,
        )
        # Refresh only the uniquely identified read-only control.
        # Subsequent polls observe state; they never repeat a trade.
        refresh_nodes = [
            node
            for node in state.get("nodes", [])
            if node.get("resource_id") == "com.hexin.plat.android:id/refresh_img"
        ]
        if refreshes < refresh_retries and len(refresh_nodes) == 1:
            bounds = refresh_nodes[0].get("bounds") or {}
            if await driver.tap(int(bounds["center_x"]), int(bounds["center_y"])) is False:
                break
            refreshes += 1
            await asyncio.sleep(float(action.get("refresh_settle_seconds", 2.5)))
        elif time.monotonic() < deadline:
            interval = max(0.01, float(action.get("status_poll_seconds", 0.5)))
            await asyncio.sleep(min(interval, deadline - time.monotonic()))
        else:
            break
        polls += 1
        state = await player.get_current_state_snapshot()
    player.journal.append(
        "order_status_verification",
        label=action.get("label", "order status"),
        phase=action.get("phase"),
        expected_statuses=expected,
        target_texts=target_texts,
        target_found=bool(target_nodes),
        observed_statuses=sorted(set(matches)),
        observed_candidates=sorted(set(observed_candidates)),
        verified=verified,
    )
    if not verified:
        if state.get("nodes"):
            player.manual_review_reason = (
                "请人工核对委托和券商业务时段（开市、休市或清算）。"
                "当前观测未能确认预期状态，确认委托和撤单结果前请勿重跑。"
            )
        logger.error("❌ order status not found: %s", expected)
    else:
        logger.info("✅ order status verified: %s", sorted(set(matches)))
    return verified


_NEW_SHARE_POPUP_TITLE = "新股批量申购"
_NEW_SHARE_SUBSCRIBE_BTN = "批量申购"
_NEW_SHARE_VIEW_BTN = "查看当日新股"
# ⊗ 关闭钮位于弹窗卡片右上角，原图坐标系(1080x2400)。仅在确认弹窗在屏时才点击，
# 永不触碰中间的「批量申购」动作按钮。
_NEW_SHARE_CLOSE_TAP = (940, 715)


def _nodes_with_text(state: Dict[str, Any], text: str) -> list[Dict[str, Any]]:
    return [n for n in state.get("nodes", []) if str(n.get("text") or "").strip() == text]


async def dismiss_new_share_popup(player, driver, action, current_state):
    # 交易 App 冷启时会在首页弹「新股批量申购」卡片，把下方活动节点盖住，导致
    # 后续带守卫的 tap 交易 匹配到 0 节点而 BLOCKED。此动作仅在确认弹窗在屏时
    # 点卡片右上角 ⊗ 关闭，其余任何屏幕静默返回 True（幂等 no-op），因此可安全
    # 紧跟在 start_app 之后，不影响无弹窗的常规启动。
    state = current_state or await player.get_current_state_snapshot()
    nodes = state.get("nodes", [])
    title = [n for n in nodes if str(n.get("text") or "").strip() == _NEW_SHARE_POPUP_TITLE]
    has_subscribe = any(str(n.get("text") or "").strip() == _NEW_SHARE_SUBSCRIBE_BTN for n in nodes)
    has_view = any(str(n.get("text") or "").strip() == _NEW_SHARE_VIEW_BTN for n in nodes)
    if not title or not has_subscribe or not has_view:
        player.journal.append("dismiss_new_share_popup", label=action.get("label"), found=False)
        return True
    x, y = _NEW_SHARE_CLOSE_TAP
    result = await driver.tap(int(x), int(y))
    if result is False:
        return False
    await asyncio.sleep(float(action.get("settle_seconds", 0.5)))
    player.journal.append(
        "dismiss_new_share_popup",
        label=action.get("label"),
        found=True,
        tap={"x": int(x), "y": int(y)},
    )
    return True


async def _confirm_dialog_account(player) -> tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Broker name on the cancel-confirm dialog ("示例证券**1234" -> "示例证券"), polled up to 5 s."""
    state = None
    for _ in range(25):
        state = await player.get_current_state_snapshot()
        accounts = [n for n in state.get("nodes", []) if n.get("resource_id") == "com.hexin.plat.android:id/account_tv"]
        if len(accounts) == 1:
            return str(accounts[0].get("text") or "").split("*")[0].strip(), state
        await asyncio.sleep(0.2)
    return None, state


async def cancel_active_order(player, driver, action, current_state):
    # Only cancel in the active section. A history header bounds the
    # search; multiple or zero current orders are refused rather
    # than guessed from lookalike history controls.
    #
    # Idempotency: with already_cancelled_is_success, an EMPTY active
    # section on a recognizable order-list page is treated as success
    # ("already cancelled / nothing to cancel") so a re-run over an
    # already-cancelled order does not explode. Ambiguity (>1 candidate)
    # and "not on the list page" still raise; only a genuinely empty
    # active section on the cancel page short-circuits.
    state = current_state or await player.get_current_state_snapshot()
    ready_seconds = min(10.0, max(0.0, float(action.get("target_ready_seconds", 0))))
    expected_account = str(action.get("expected_account_text") or "").strip()
    for _ in range(3):
        candidates, page_ok = _active_cancel_candidates(state, action)
        # Poll instead of a fixed wait: the cancel bar only renders once the list holds a cancellable order.
        deadline = time.monotonic() + ready_seconds
        while not candidates and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
            state = await player.get_current_state_snapshot()
            candidates, page_ok = _active_cancel_candidates(state, action)
        if len(candidates) != 1:
            break
        target = candidates[0]
        bounds = target["bounds"]
        player.journal.append(
            "cancel_target",
            label=action.get("label", "active order"),
            found=True,
            text=target.get("text"),
            bounds=bounds,
        )
        result = await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
        if result is False:
            return False
        await asyncio.sleep(float(action.get("settle_seconds", 1.0)))
        if not expected_account:
            return True
        # Right after an in-place broker switch the list can still be the previous
        # broker's. The confirm dialog names the real account; nothing is sent until 确认撤单.
        account, dialog = await _confirm_dialog_account(player)
        if account == expected_account:
            return True
        player.journal.append(
            "cancel_account_mismatch", expected=expected_account, observed=account
        )
        cancel_buttons = [
            n for n in (dialog or {}).get("nodes", []) if n.get("resource_id") == "com.hexin.plat.android:id/cancel_btn"
        ]
        if account is None or len(cancel_buttons) != 1:
            return False
        logger.warning("🛑 Cancel dialog shows %s, expected %s; dismissing and re-reading the list",
                       account, expected_account)
        bounds = cancel_buttons[0].get("bounds") or {}
        await driver.tap(int(bounds["center_x"]), int(bounds["center_y"]))
        await asyncio.sleep(1.0)
        state = await player.get_current_state_snapshot()
    else:
        raise ValueError("cancel dialog kept naming another account")
    if (
        not candidates
        and page_ok
        and bool(action.get("already_cancelled_is_success", False))
    ):
        player.journal.append(
            "cancel_target",
            label=action.get("label", "active order"),
            found=False,
            already_cancelled=True,
            page="order_list",
        )
        return True
    player.journal.append(
        "cancel_target",
        label=action.get("label", "active order"),
        found=False,
    )
    raise ValueError("active order was not uniquely identifiable")

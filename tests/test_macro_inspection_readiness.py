"""Regression coverage for delayed session UI, order status, and text entry."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mobilerun.capabilities import resolve_capabilities
from mobilerun.macro.replay import MacroPlayer

PREFIX = "com.hexin.plat.android:id/"


def _node(text, y, resource_id=""):
    return {
        "text": text,
        "resource_id": resource_id,
        "bounds": {"left": 10, "top": y, "right": 200, "bottom": y + 40,
                   "center_x": 105, "center_y": y + 20},
    }


def _player(tmp_path, states):
    driver = SimpleNamespace(tap=AsyncMock(return_value=True),
                             swipe=AsyncMock(return_value=True),
                             input_text=AsyncMock(return_value=True))
    player = MacroPlayer(journal_path=str(tmp_path / "journal.jsonl"),
                         action_set=resolve_capabilities(["broker_inspection"]))
    player._initialize_driver = AsyncMock(return_value=driver)
    player.get_current_state_snapshot = AsyncMock(side_effect=states)
    return player, driver


def test_session_waits_for_navigation_before_scrolling(tmp_path):
    trade = {"nodes": [_node("交易", 2200, PREFIX + "title")]}
    account = {"nodes": [_node("账户", 100, PREFIX + "account_info_view")]}
    broker = {"nodes": [_node("Example Broker", 300, PREFIX + "wt_multi_data_item_qs_name")]}
    logged_in = {"nodes": [_node("Example Broker", 100, PREFIX + "page_title_view")]}
    player, driver = _player(tmp_path, [{"nodes": []}, trade, account, broker, logged_in])
    action = {"broker_name": "Example Broker", "session_ready_seconds": 1,
              "session_poll_seconds": 0, "settle_seconds": 0,
              "login_poll_seconds": 0, "max_broker_scrolls": 0}

    assert asyncio.run(player.replay_action({"action_type": "ensure_broker_session", **action})) is True
    driver.swipe.assert_not_awaited()
    assert driver.tap.await_count == 3


def test_session_never_scrolls_unrecognized_screen(tmp_path):
    player, driver = _player(tmp_path, [{"nodes": [_node("News", 100)]}])
    action = {"broker_name": "Example Broker", "session_ready_seconds": 0,
              "max_broker_scrolls": 12, "login_settle_polls": 1,
              "login_poll_seconds": 0}

    assert asyncio.run(player.replay_action({"action_type": "ensure_broker_session", **action})) is False
    driver.swipe.assert_not_awaited()
    driver.tap.assert_not_awaited()
    events = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text().splitlines()]
    assert events[-1]["reason"] == "session_ui_not_ready"


def test_cancel_status_waits_without_repeating_cancel(tmp_path):
    waiting = {"nodes": [_node("Example ETF", 500), _node("已报待撤(基金)", 550)]}
    cancelled = {"nodes": [_node("Example ETF", 500), _node("全部撤单(基金)", 550)]}
    player, driver = _player(tmp_path, [cancelled])
    action = {"action_type": "verify_order_status", "phase": "cancelled",
              "target_texts": "Example ETF", "status_texts": "全部撤单(*)",
              "status_wait_seconds": 1, "status_poll_seconds": 0}

    assert asyncio.run(player.replay_action(action, current_state=waiting)) is True
    driver.tap.assert_not_awaited()
    event = json.loads((tmp_path / "journal.jsonl").read_text().splitlines()[-1])
    assert event["observed_statuses"] == ["全部撤单(基金)"]


def test_old_cancelled_row_does_not_prove_current_order_cancelled(tmp_path):
    state = {"nodes": [_node("Example ETF", 500), _node("已报待撤(基金)", 550),
                       _node("Example ETF", 900), _node("全部撤单(基金)", 950)]}
    player, driver = _player(tmp_path, [])
    action = {"action_type": "verify_order_status", "phase": "cancelled",
              "target_texts": "Example ETF", "status_texts": "全部撤单(*)",
              "refresh_retries": 0, "status_wait_seconds": 0}

    assert asyncio.run(player.replay_action(action, current_state=state)) is False
    driver.tap.assert_not_awaited()
    event = json.loads((tmp_path / "journal.jsonl").read_text().splitlines()[-1])
    assert event["observed_candidates"] == ["已报待撤(基金)"]


@pytest.mark.parametrize("action_type", ["input_text", "input_node_text"])
def test_failed_second_input_verification_stops_before_submission(tmp_path, action_type):
    wrong = {"nodes": [_node("wrong", 100)]}
    player, driver = _player(tmp_path, [wrong, wrong])
    action = {"action_type": action_type, "text": "expected", "clear": True,
              "target_x": 100, "target_y": 120, "settle_seconds": 0,
              "source_selector": {"resource_id": "source"}}
    source = {"nodes": [_node("expected", 500, "source")]}

    assert asyncio.run(player.replay_action(action, current_state=source)) is False
    assert driver.input_text.await_count == 2


def test_nonclearing_input_does_not_append_on_retry(tmp_path):
    player, driver = _player(tmp_path, [{"nodes": [_node("partial", 100)]}])
    action = {"action_type": "input_text", "text": "expected", "clear": False,
              "target_x": 100, "target_y": 120, "settle_seconds": 0}

    assert asyncio.run(player.replay_action(action)) is False
    assert driver.input_text.await_count == 1


def test_dark_observation_channel_fails_fast(tmp_path):
    player, driver = _player(tmp_path, [{"nodes": []}] * 6)
    action = {"broker_name": "Example Broker", "session_ready_seconds": 60,
              "session_poll_seconds": 0, "state_degraded_polls": 4}

    assert asyncio.run(player.replay_action({"action_type": "ensure_broker_session", **action})) is False
    driver.tap.assert_not_awaited()
    assert player.get_current_state_snapshot.await_count == 4
    events = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text().splitlines()]
    reasons = [e["reason"] for e in events if e["event"] == "broker_session"]
    assert reasons == ["state_observation_degraded"]


def test_tap_then_dark_channel_stops_polling(tmp_path):
    broker = {"nodes": [_node("Example Broker", 300, PREFIX + "wt_multi_data_item_qs_name")]}
    player, driver = _player(tmp_path, [broker] + [{"nodes": []}] * 4)
    action = {"broker_name": "Example Broker", "session_ready_seconds": 30,
              "session_poll_seconds": 0, "settle_seconds": 0,
              "login_poll_seconds": 0, "login_settle_polls": 10,
              "state_degraded_polls": 4, "max_broker_scrolls": 0}

    assert asyncio.run(player.replay_action({"action_type": "ensure_broker_session", **action})) is False
    assert driver.tap.await_count == 1
    assert player.get_current_state_snapshot.await_count == 5
    events = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text().splitlines()]
    degraded = [e for e in events if e.get("reason") == "state_observation_degraded"]
    not_ready = [e for e in events if e.get("reason") == "session_ui_not_ready"]
    assert len(degraded) == 1
    assert not_ready == []


def test_timeout_event_records_observed_evidence(tmp_path):
    news = {"nodes": [_node("News", 100)], "phone_state": {"packageName": "com.other.app"}}
    player, driver = _player(tmp_path, [news])
    action = {"broker_name": "Example Broker", "session_ready_seconds": 0,
              "max_broker_scrolls": 12, "login_settle_polls": 1, "login_poll_seconds": 0}

    assert asyncio.run(player.replay_action({"action_type": "ensure_broker_session", **action})) is False
    driver.tap.assert_not_awaited()
    events = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text().splitlines()]
    event = [e for e in events if e.get("reason") == "session_ui_not_ready"][-1]
    assert event["observed_node_count"] == 1
    assert event["observed_package"] == "com.other.app"
    assert event["ready_node_count"] == 0


def test_stalled_readiness_pokes_app_to_foreground(tmp_path):
    shell = AsyncMock(return_value="")
    driver = SimpleNamespace(tap=AsyncMock(return_value=True),
                             swipe=AsyncMock(return_value=True),
                             input_text=AsyncMock(return_value=True),
                             device=SimpleNamespace(shell=shell))
    player = MacroPlayer(journal_path=str(tmp_path / "journal.jsonl"),
                         delay_between_actions=0, app_package="com.example.app",
                         action_set=resolve_capabilities(["broker_inspection"]))
    player._initialize_driver = AsyncMock(return_value=driver)
    busy = {"nodes": [_node("Busy", 100)]}
    ready = {"nodes": [_node("Example Broker", 100, PREFIX + "page_title_view")]}
    player.get_current_state_snapshot = AsyncMock(side_effect=[busy] * 6 + [ready])
    action = {"broker_name": "Example Broker", "session_ready_seconds": 60,
              "session_poll_seconds": 0, "poke_at_poll": 3,
              "poke_settle_seconds": 0, "login_poll_seconds": 0}

    assert asyncio.run(player.replay_action({"action_type": "ensure_broker_session", **action})) is True
    assert shell.await_count == 2
    invoked = shell.await_args_list[0].args[0]
    assert "monkey -p com.example.app" in invoked


def test_full_page_broker_selection_list_picks_broker(tmp_path):
    home = {"nodes": [_node("交易", 2200, PREFIX + "title")]}
    selection = {"nodes": [_node("", 0, PREFIX + "sales_list"),
                           _node("Example Broker", 600,
                                 PREFIX + "tv_wt_qs_list_item_label_title")]}
    broker_page = {"nodes": [_node("Example Broker", 100, PREFIX + "page_title_view")]}
    player, driver = _player(tmp_path, [home, selection, broker_page])
    action = {"broker_name": "Example Broker", "session_ready_seconds": 5,
              "session_poll_seconds": 0, "settle_seconds": 0,
              "login_poll_seconds": 0, "login_settle_polls": 1,
              "max_broker_scrolls": 12}

    assert asyncio.run(player.replay_action({"action_type": "ensure_broker_session", **action})) is True
    assert driver.tap.await_count == 2
    driver.swipe.assert_not_awaited()
    events = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text().splitlines()]
    final = [e for e in events if e["event"] == "broker_session" and e.get("reason") is None][-1]
    assert final["selected"] is True
    assert final["login_required"] is False


def test_edge_sitting_broker_card_is_nudged_before_tap(tmp_path):
    def row(y):
        return _node("Example Broker", y, PREFIX + "tv_wt_qs_list_item_label_title")

    home = {"nodes": [_node("交易", 2200, PREFIX + "title")]}
    selection_edge = {
        "nodes": [_node("", 0, PREFIX + "sales_list"), row(2250)],
        "screen": {"width": 1080, "height": 2400},
    }
    selection_middle = {
        "nodes": [_node("", 0, PREFIX + "sales_list"), row(600)],
        "screen": {"width": 1080, "height": 2400},
    }
    broker_page = {"nodes": [_node("Example Broker", 100, PREFIX + "page_title_view")]}
    player, driver = _player(tmp_path, [home, selection_edge, selection_middle, broker_page])
    action = {"broker_name": "Example Broker", "session_ready_seconds": 5,
              "session_poll_seconds": 0, "settle_seconds": 0,
              "login_poll_seconds": 0, "login_settle_polls": 1,
              "max_broker_scrolls": 12}

    assert asyncio.run(player.replay_action({"action_type": "ensure_broker_session", **action})) is True
    driver.swipe.assert_awaited_once()
    assert driver.tap.await_count == 2


def test_session_switches_in_place_from_trade_subpage(tmp_path):
    # On a 撤单 page the title-bar switcher is used, so the bottom 交易 tab is never tapped.
    cancel_page = {"nodes": [_node("Other Broker", 100, PREFIX + "page_title_view"),
                             _node("", 100, PREFIX + "right_arrow_image"),
                             _node("交易", 2200, PREFIX + "title")]}
    sheet = {"nodes": [_node("Example Broker", 600, PREFIX + "wt_multi_data_item_qs_name")]}
    switched = {"nodes": [_node("Example Broker", 100, PREFIX + "page_title_view")]}
    player, driver = _player(tmp_path, [cancel_page, sheet, switched])
    action = {"broker_name": "Example Broker", "session_ready_seconds": 1,
              "session_poll_seconds": 0, "settle_seconds": 0,
              "login_poll_seconds": 0, "login_settle_polls": 1}

    assert asyncio.run(player.replay_action({"action_type": "ensure_broker_session", **action})) is True
    assert [c.args for c in driver.tap.await_args_list] == [(105, 120), (105, 620)]


def test_login_focuses_field_and_ticks_keep_online_before_typing(tmp_path):
    # Real sheet opens unfocused; the keyboard panel (with the keep-online box) shows after a tap.
    field = _node("请输入交易密码", 300, PREFIX + "weituo_edit_trade_password")
    login = {"nodes": [_node("Example Broker", 100, PREFIX + "qs_name"), field]}
    keyboard = {"nodes": [field, {**_node("", 1700, PREFIX + "checked_tv"), "checked": False},
                          _node("保持在线3小时", 1700, PREFIX + "rtv_keeplogin_tips"),
                          _node("登录", 2000, PREFIX + "keyboard_key_imeaction")]}
    login_btn = {"nodes": [_node("登录", 400, PREFIX + "weituo_btn_login")]}
    logged_in = {"nodes": [_node("Example Broker", 100, PREFIX + "page_title_view")]}
    player, driver = _player(tmp_path, [login, keyboard, keyboard, login_btn, logged_in])
    stub = AsyncMock(return_value="000000")
    player.resolve_secret = stub
    action = {"broker_name": "Example Broker", "secret_id": "s", "session_ready_seconds": 1,
              "session_poll_seconds": 0, "settle_seconds": 0, "login_settle_seconds": 0,
              "login_poll_seconds": 0, "login_settle_polls": 1, "login_dialog_retries": 0}

    assert asyncio.run(player.replay_action({"action_type": "ensure_broker_session", **action})) is True
    taps = [c.args for c in driver.tap.await_args_list]
    assert taps[:2] == [(105, 320), (105, 1720)]  # focus field, then keep-online box, then type
    driver.input_text.assert_awaited_once()
    events = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text().splitlines()]
    assert any(event.get("event") == "broker_session" and event.get("keep_login_ticked") for event in events)


def test_login_selects_keep_online_duration_popup_before_typing(tmp_path):
    field = _node("请输入交易密码", 300, PREFIX + "weituo_edit_trade_password")
    login = {"nodes": [_node("Example Broker", 100, PREFIX + "qs_name"), field]}
    keyboard = {"nodes": [field, {**_node("", 1700, PREFIX + "checked_tv"), "checked": False},
                          _node("保持在线3小时", 1700, PREFIX + "rtv_keeplogin_tips"),
                          _node("登录", 2000, PREFIX + "keyboard_key_imeaction")]}
    popup = {"nodes": [field,
                       _node("保持在线时间", 600, PREFIX + "tv_keeplogin_time_title"),
                       _node("24小时", 700, PREFIX + "tv_keeplogin_24h"),
                       _node("3小时", 800, PREFIX + "tv_keeplogin_3h"),
                       _node("不保持在线", 900, PREFIX + "tv_keeplogin_none"),
                       _node("提示", 1000, PREFIX + "tv_keeplogin_tips")]}
    keyboard_clear = {"nodes": [field,
                                _node("登录", 2000, PREFIX + "keyboard_key_imeaction")]}
    login_btn = {"nodes": [_node("登录", 400, PREFIX + "weituo_btn_login")]}
    logged_in = {"nodes": [_node("Example Broker", 100, PREFIX + "page_title_view")]}
    player, driver = _player(
        tmp_path, [login, keyboard, popup, keyboard_clear, login_btn, logged_in]
    )
    setattr(player, "resolve_secret", AsyncMock(return_value="000000"))
    action = {"broker_name": "Example Broker", "secret_id": "s", "session_ready_seconds": 1,
              "session_poll_seconds": 0, "settle_seconds": 0, "login_settle_seconds": 0,
              "login_poll_seconds": 0, "login_settle_polls": 1, "login_dialog_retries": 0,
              "keep_online_settle_seconds": 0}

    assert asyncio.run(player.replay_action({"action_type": "ensure_broker_session", **action})) is True
    taps = [c.args for c in driver.tap.await_args_list]
    assert taps[:3] == [(105, 320), (105, 1720), (105, 820)]
    driver.input_text.assert_awaited_once()
    events = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text().splitlines()]
    assert any(event.get("event") == "keep_online_popup" and event.get("option") == "3h" for event in events)


def test_residual_keep_online_popup_is_cleared_before_selecting_broker(tmp_path):
    popup = {"nodes": [
        _node("保持在线时间", 600, PREFIX + "tv_keeplogin_time_title"),
        _node("24小时", 700, PREFIX + "tv_keeplogin_24h"),
        _node("3小时", 800, PREFIX + "tv_keeplogin_3h"),
        _node("不保持在线", 900, PREFIX + "tv_keeplogin_none"),
        _node("提示", 1000, PREFIX + "tv_keeplogin_tips"),
    ]}
    logged_in = {"nodes": [_node("Example Broker", 100, PREFIX + "page_title_view")]}
    player, driver = _player(tmp_path, [popup, logged_in])
    action = {"broker_name": "Example Broker", "session_ready_seconds": 1,
              "session_poll_seconds": 0, "settle_seconds": 0,
              "keep_online_settle_seconds": 0}

    assert asyncio.run(player.replay_action({"action_type": "ensure_broker_session", **action})) is True
    assert [c.args for c in driver.tap.await_args_list] == [(105, 820)]
    events = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text().splitlines()]
    assert any(event.get("event") == "keep_online_popup" and event.get("selected") for event in events)


def test_idempotent_cancel_modal_is_dismissed_before_login(tmp_path):
    modal = {"nodes": [
        _node("撤单失败", 500, PREFIX + "dialog_title"),
        _node("医疗ETF: 当前订单已经全部撤单 ,不支持撤单", 700),
        _node("确认", 900, PREFIX + "cancel_btn"),
    ]}
    field = _node("请输入交易密码", 300, PREFIX + "weituo_edit_trade_password")
    login = {"nodes": [_node("Example Broker", 100, PREFIX + "qs_name"), field]}
    keyboard = {"nodes": [field, _node("登录", 2000, PREFIX + "keyboard_key_imeaction")]}
    login_btn = {"nodes": [_node("登录", 400, PREFIX + "weituo_btn_login")]}
    logged_in = {"nodes": [_node("Example Broker", 100, PREFIX + "page_title_view")]}
    player, driver = _player(tmp_path, [modal, login, keyboard, login_btn, logged_in])
    setattr(player, "resolve_secret", AsyncMock(return_value="000000"))
    action = {"broker_name": "Example Broker", "secret_id": "s", "session_ready_seconds": 1,
              "session_poll_seconds": 0, "settle_seconds": 0, "login_settle_seconds": 0,
              "login_poll_seconds": 0, "login_settle_polls": 1, "login_dialog_retries": 0,
              "cancel_result_settle_seconds": 0}

    assert asyncio.run(player.replay_action({"action_type": "ensure_broker_session", **action})) is True
    taps = [c.args for c in driver.tap.await_args_list]
    assert taps[0] == (105, 920)
    assert (105, 420) in taps
    events = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text().splitlines()]
    dismissed = [event for event in events if event.get("event") == "cancel_result_modal"]
    assert dismissed and dismissed[0]["idempotent_success"] is True
    assert "当前订单已经全部撤单" in dismissed[0]["text"]
    assert any(event.get("event") == "broker_session" and event.get("selected") for event in events)


def test_cancel_polls_until_cancel_bar_renders(tmp_path):
    header = _node("状态", 400)
    loading = {"nodes": [header]}
    ready = {"nodes": [header, _node("撤买", 650, PREFIX + "che_buy_tv")]}
    player, driver = _player(tmp_path, [loading, ready])
    action = {"action_type": "cancel_active_order", "allowed_cancel_texts": "撤买",
              "cancel_target_text": "撤买", "allow_missing_history_boundary": True,
              "target_ready_seconds": 3, "settle_seconds": 0}

    assert asyncio.run(player.replay_action(action)) is True
    assert [c.args for c in driver.tap.await_args_list] == [(105, 670)]


def test_checkable_nodes_keep_checked_state():
    from mobilerun.macro.state import normalize_ui_state

    state = normalize_ui_state({"elements": [
        {"resourceId": "a", "checkedState": "isChecked=False"},
        {"resourceId": "b", "checkedState": ""},
    ]})
    assert [n.get("checked") for n in state["nodes"]] == [False, None]


def test_cancel_dismisses_dialog_naming_previous_broker(tmp_path):
    # Stale list after an in-place switch: 撤买 opens A's dialog while we are on B.
    header = _node("状态", 400)
    listed = {"nodes": [header, _node("撤买", 650, PREFIX + "che_buy_tv")]}
    stale_dialog = {"nodes": [_node("A证券**1111", 1133, PREFIX + "account_tv"),
                              _node("取消", 1400, PREFIX + "cancel_btn")]}
    right_dialog = {"nodes": [_node("B证券**2222", 1133, PREFIX + "account_tv")]}
    player, driver = _player(tmp_path, [listed, stale_dialog, listed, right_dialog])
    action = {"action_type": "cancel_active_order", "allowed_cancel_texts": "撤买",
              "cancel_target_text": "撤买", "allow_missing_history_boundary": True,
              "expected_account_text": "B证券", "settle_seconds": 0}

    assert asyncio.run(player.replay_action(action)) is True
    assert [c.args for c in driver.tap.await_args_list] == [(105, 670), (105, 1420), (105, 670)]

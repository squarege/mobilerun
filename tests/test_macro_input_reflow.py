"""Input verification must follow the intended field when the UI reflows."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mobilerun.macro.replay import MacroPlayer


def field(text, y, resource_id='example:id/code'):
    return {'resource_id': resource_id, 'class': 'EditText', 'text': text,
            'bounds': {'left': 40, 'top': y, 'right': 400, 'bottom': y + 100,
                       'center_x': 220, 'center_y': y + 50}}


def make_player(after_states):
    instance = MacroPlayer(delay_between_actions=0)
    driver = SimpleNamespace(tap=AsyncMock(return_value=True), input_text=AsyncMock(return_value=True))
    instance._initialize_driver = AsyncMock(return_value=driver)
    states = iter(after_states)
    latest = after_states[-1]

    async def observe():
        nonlocal latest
        latest = next(states, latest)
        return latest

    instance.get_current_state_snapshot = AsyncMock(side_effect=observe)
    return instance, driver


@pytest.mark.parametrize('operation', ['input_text', 'input_node_text'])
def test_successful_input_follows_same_field_after_layout_moves(operation):
    source = {'resource_id': 'example:id/source', 'text': '123456'}
    before = {'nodes': [field('', 400), source]}
    after = {'nodes': [field('123456', 1200), source]}
    instance, driver = make_player([after, after])
    action = {'action_type': operation, 'text': '123456', 'clear': True,
              'target_x': 220, 'target_y': 450, 'settle_seconds': 0,
              'source_selector': {'resource_id': 'example:id/source'}}
    assert asyncio.run(instance.replay_action(action, current_state=before))
    assert driver.input_text.await_count == 1
    assert driver.tap.await_count == 1


def test_wrong_value_in_moved_field_retries_at_its_new_location():
    before = {'nodes': [field('', 400)]}
    wrong = {'nodes': [field('partial', 1200)]}
    correct = {'nodes': [field('123456', 1200)]}
    instance, driver = make_player([wrong, correct])
    assert asyncio.run(instance.replay_action(
        {'action_type': 'input_text', 'text': '123456', 'clear': True,
         'target_x': 220, 'target_y': 450, 'settle_seconds': 0}, current_state=before))
    assert driver.tap.await_args_list[1].args == (220, 1250)


def test_same_text_in_another_field_cannot_satisfy_input_verification():
    before = {'nodes': [field('', 400)]}
    after = {'nodes': [field('wrong', 1200), field('123456', 400, 'example:id/other')]}
    instance, driver = make_player([after, after])
    assert not asyncio.run(instance.replay_action(
        {'action_type': 'input_text', 'text': '123456', 'clear': False,
         'target_x': 220, 'target_y': 450, 'settle_seconds': 0}, current_state=before))
    assert driver.input_text.await_count == 1


def test_duplicate_target_ids_do_not_authorize_retry_on_a_stale_coordinate():
    before = {'nodes': [field('', 400)]}
    after = {'nodes': [field('wrong', 1200), field('123456', 800)]}
    instance, driver = make_player([after, after])
    assert not asyncio.run(instance.replay_action(
        {'action_type': 'input_text', 'text': '123456', 'clear': True,
         'target_x': 220, 'target_y': 450, 'settle_seconds': 0,
         'target_ready_seconds': 0}, current_state=before))
    assert driver.input_text.await_count == 1
    assert driver.tap.await_count == 1


@pytest.mark.parametrize('operation', ['input_text', 'input_node_text'])
@pytest.mark.parametrize('transition', ['missing', 'duplicate'])
def test_input_waits_for_transient_target_to_become_unique(operation, transition):
    source = {'resource_id': 'example:id/source', 'text': '123456'}
    before = {'nodes': [field('', 400), source]}
    transient = {'nodes': []} if transition == 'missing' else {
        'nodes': [field('123456', 400), field('', 1200)]}
    stable = {'nodes': [field('123456', 1200), source]}
    instance, driver = make_player([transient, stable])
    action = {'action_type': operation, 'text': '123456', 'clear': True,
              'target_x': 220, 'target_y': 450, 'settle_seconds': 0,
              'target_ready_seconds': 1, 'source_selector': {'resource_id': 'example:id/source'}}
    assert asyncio.run(instance.replay_action(action, current_state=before))
    assert driver.input_text.await_count == 1
    assert driver.tap.await_count == 1


def test_missing_target_stops_when_stability_wait_expires():
    before = {'nodes': [field('', 400)]}
    instance, driver = make_player([{'nodes': []}])
    assert not asyncio.run(instance.replay_action(
        {'action_type': 'input_text', 'text': '123456', 'clear': True,
         'target_x': 220, 'target_y': 450, 'settle_seconds': 0,
         'target_ready_seconds': 0}, current_state=before))
    assert driver.input_text.await_count == 1
    assert driver.tap.await_count == 1

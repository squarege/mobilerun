"""Opt-in broker inspection actions and recovery rules."""

from mobilerun.capabilities.broker_inspection import actions, recovery
from mobilerun.macro.action_spec import ActionSpec


def _label(action):
    return str(action.get("label") or action.get("phase") or "")


ACTIONS = {
    "ensure_broker_session": ActionSpec(
        actions.ensure_broker_session,
        required_fields=("broker_name",),
        recovery_fields=("broker_name",),
        establishes_context=True,
        verify_completion=recovery.verify_session,
        record_completion=recovery.record_session,
        describe=lambda action: str(action.get("broker_name") or ""),
    ),
    "verify_money_sum": ActionSpec(
        actions.verify_money_sum,
        recovery_fields=("sources", "target"),
        readiness_error=actions.money_input_error,
        describe=_label,
    ),
    "verify_order_status": ActionSpec(
        actions.verify_order_status,
        required_fields=("status_texts",),
        recovery_fields=("status_texts",),
        describe=_label,
    ),
    "cancel_active_order": ActionSpec(
        actions.cancel_active_order,
        required_fields=("history_header_text",),
        high_risk=True,
        describe=_label,
    ),
}

RECOVERY_RULES = recovery.RECOVERY_RULES

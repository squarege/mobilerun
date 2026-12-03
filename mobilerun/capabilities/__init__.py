"""Compose a per-run action set from the capabilities shipped with Mobilerun."""

from __future__ import annotations

from typing import Any

from mobilerun.macro.action_spec import ActionSet
from mobilerun.macro.actions import BUILTIN_ACTIONS

# Preserve implicit capability only for the shared legacy inspection workflow.
# An explicitly empty list opts out even for this ID.
_LEGACY_BROKER_WORKFLOW = "broker-daily-inspection"


def _broker_inspection() -> ActionSet:
    from mobilerun.capabilities.broker_inspection import ACTIONS, RECOVERY_RULES
    from mobilerun.capabilities.broker_inspection.readiness import TRADE_TAB_READINESS

    return ActionSet(ACTIONS, (RECOVERY_RULES,), (TRADE_TAB_READINESS,))


_CAPABILITIES = {"broker_inspection": _broker_inspection}
CAPABILITY_NAMES = tuple(_CAPABILITIES)


def workflow_capability_names(workflow_id: str, metadata: dict[str, Any]) -> list[str]:
    names = metadata.get(
        "capabilities", ["broker_inspection"] if workflow_id == _LEGACY_BROKER_WORKFLOW else []
    )
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise ValueError("capabilities must be a list of registered capability names")
    return names


def resolve_capabilities(names: list[str] | tuple[str, ...]) -> ActionSet:
    actions = dict(BUILTIN_ACTIONS)
    rules = []
    tap_readiness = []
    for name in names:
        if name not in _CAPABILITIES:
            raise ValueError(f"unknown capability {name!r}")
        capability = _CAPABILITIES[name]()
        overlap = actions.keys() & capability.actions.keys()
        if overlap:
            raise ValueError(
                f"capability {name!r} re-registers actions: {', '.join(sorted(overlap))}"
            )
        actions.update(capability.actions)
        rules.extend(capability.recovery_rules)
        tap_readiness.extend(capability.tap_readiness)
    return ActionSet(actions, tuple(rules), tuple(tap_readiness))

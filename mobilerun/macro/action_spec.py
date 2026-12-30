"""Contracts shared by workflow validation, replay, and scoped recovery."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Protocol

if TYPE_CHECKING:
    from mobilerun.macro.journal import RunJournal

Action = dict[str, Any]
State = dict[str, Any]


class ActionContext(Protocol):
    """Services a capability-specific action may use without owning replay control."""

    app_package: str | None
    state_threshold: float
    journal: RunJournal
    manual_review_reason: str | None
    # Why the action failed, for the divergence and the failure reason.
    action_error: str | None

    async def get_current_state_snapshot(self) -> State: ...

    async def resolve_secret(self, secret_id: str | None) -> str | None: ...


ActionHandler = Callable[[ActionContext, Any, Action, State | None], Awaitable[bool]]
CompletionCheck = Callable[[ActionContext, Action, Action | None, State], tuple[bool, str]]


@dataclass(frozen=True)
class ActionSpec:
    handler: ActionHandler
    recovery_fields: tuple[str, ...] | None = None
    required_fields: tuple[str, ...] = ()
    high_risk: bool = False
    establishes_context: bool = False
    readiness_error: Callable[[Action, State], str | None] | None = None
    verify_completion: CompletionCheck | None = None
    record_completion: Callable[[ActionContext, Action], None] | None = None
    describe: Callable[[Action], str] | None = None
    # The only tools offered when this step fails. They are offered for no other step.
    recovery_tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class RecoveryRules:
    package: str
    page_notes: str
    known_action: Callable[[State], Action | None]

    def applies_to(self, state: State) -> bool:
        return (state.get("phone_state") or {}).get("package") == self.package


@dataclass(frozen=True)
class TapReadiness:
    package: str
    selector: dict[str, str]
    screen_blocked: Callable[[State], bool]
    timeout: float = 20.0


@dataclass(frozen=True)
class ActionSet:
    actions: dict[str, ActionSpec]
    recovery_rules: tuple[RecoveryRules, ...] = ()
    tap_readiness: tuple[TapReadiness, ...] = ()


def recovery_actions(
    specs: dict[str, ActionSpec], failed_kind: str = ""
) -> dict[str, tuple[str, ...]]:
    own = specs[failed_kind].recovery_tools if failed_kind in specs else ()
    reserved = {tool for spec in specs.values() for tool in spec.recovery_tools}
    return {
        "inspect": (),
        **{
            name: spec.recovery_fields
            for name, spec in specs.items()
            if spec.recovery_fields is not None
            and not spec.high_risk
            and (name in own if own else name not in reserved)
        },
    }


def action_name(action: Action) -> str:
    value = action.get("action_type", action.get("type", ""))
    return value if isinstance(value, str) else ""


def is_high_risk_action(action: Action, specs: dict[str, ActionSpec]) -> bool:
    """Apply the same side-effect classification in authoring and replay."""
    kind = action_name(action)
    spec = specs.get(kind)
    return (
        str(action.get("risk") or "").lower() == "high"
        or str(action.get("side_effect") or "").lower() == "irreversible"
        or bool(spec and spec.high_risk)
        or kind in {"send", "submit", "purchase", "pay", "delete", "authorize", "confirm", "cancel_active_order"}
    )

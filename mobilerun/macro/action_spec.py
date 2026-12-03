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


def recovery_actions(specs: dict[str, ActionSpec]) -> dict[str, tuple[str, ...]]:
    return {
        "inspect": (),
        **{
            name: spec.recovery_fields
            for name, spec in specs.items()
            if spec.recovery_fields is not None and not spec.high_risk
        },
    }


def action_name(action: Action) -> str:
    value = action.get("action_type", action.get("type", ""))
    return value if isinstance(value, str) else ""

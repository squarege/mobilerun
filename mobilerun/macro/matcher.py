"""State matching for guarded macro replay."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Tuple

from mobilerun.macro.state import node_semantic_key


@dataclass(frozen=True)
class StateMatchResult:
    matches: bool
    score: float
    reason: str


def compare_states(
    saved_state: Dict[str, Any],
    current_state: Dict[str, Any],
    threshold: float = 0.85,
) -> StateMatchResult:
    saved_phone = saved_state.get("phone_state") or {}
    current_phone = current_state.get("phone_state") or {}
    for field in ("package", "activity"):
        saved_value = saved_phone.get(field)
        current_value = current_phone.get(field)
        # An expected package/activity must be observed, not merely absent from
        # a stale or degraded tree (e.g. a notification-shade dump with package
        # null used to pass this guard).
        if saved_value and current_value != saved_value:
            return StateMatchResult(
                False,
                0.0,
                f"{field} mismatch: expected {saved_value!r}, observed {current_value!r}",
            )

    saved_nodes = [n for n in (saved_state.get("nodes") or []) if _specified_fields(n)]
    current_nodes = current_state.get("nodes") or []
    if not saved_nodes and not saved_phone and not current_phone:
        return StateMatchResult(False, 0.0, "state contains no matchable evidence")

    if saved_nodes:
        # The node list is a PRESENCE requirement: the step may proceed once every
        # node the author specified (by the fields they supplied) is present. We
        # deliberately do NOT score whole-screen similarity, so a different overall
        # layout (e.g. an account with no holdings, or optional extra fields) does
        # not fail the gate just because the page tree differs.
        node_score = _presence_score(saved_nodes, current_nodes)
    else:
        # A phone-only guard intentionally checks the app context while
        # allowing the page's volatile accessibility tree to vary.
        node_score = 1.0

    phone_score = _phone_score(saved_state, current_state)
    score = round((node_score * 0.85) + (phone_score * 0.15), 4)

    if score >= threshold:
        return StateMatchResult(True, score, f"state matched with score {score:.2f}")

    return StateMatchResult(
        False,
        score,
        f"state similarity {score:.2f} below threshold {threshold:.2f}",
    )


_MATCH_FIELDS = (
    "resource_id",
    "class",
    "text",
    "content_description",
    "clickable",
    "enabled",
    "focused",
)


def _specified_fields(node: Dict[str, Any]) -> bool:
    """True if the node specifies at least one matchable field."""
    return any(
        node.get(k) is not None and node.get(k) != "" for k in _MATCH_FIELDS
    )


def _presence_score(saved_nodes: list[Dict[str, Any]], current_nodes: list[Dict[str, Any]]) -> float:
    """Fraction of the author-specified nodes that are present in *current_nodes*."""
    if not saved_nodes:
        return 1.0
    if not current_nodes:
        return 0.0
    matched = sum(1 for sn in saved_nodes if _node_satisfied(sn, current_nodes))
    return matched / len(saved_nodes)


def _node_satisfied(saved_node: Dict[str, Any], current_nodes: list[Dict[str, Any]]) -> bool:
    """True if any current node agrees on every field this saved node specifies."""
    for current_node in current_nodes:
        if all(
            current_node.get(k) == saved_node.get(k)
            for k in _MATCH_FIELDS
            if saved_node.get(k) is not None and saved_node.get(k) != ""
        ):
            return True
    return False


def _node_key_set(state: Dict[str, Any]) -> set[Tuple[Any, ...]]:
    return {
        node_semantic_key(node)
        for node in state.get("nodes", [])
        if any(part is not None and part != "" for part in node_semantic_key(node))
    }


def _stable_resource_ids(state: Dict[str, Any]) -> set[str]:
    return {
        str(node.get("resource_id"))
        for node in state.get("nodes", [])
        if node.get("resource_id")
    }


def _phone_score(saved_state: Dict[str, Any], current_state: Dict[str, Any]) -> float:
    saved_phone = saved_state.get("phone_state") or {}
    current_phone = current_state.get("phone_state") or {}
    fields = [
        field
        for field in ("package", "activity")
        if saved_phone.get(field) is not None and current_phone.get(field) is not None
    ]
    if not fields:
        return 1.0
    matches = sum(
        1 for field in fields if saved_phone.get(field) == current_phone.get(field)
    )
    return matches / len(fields)

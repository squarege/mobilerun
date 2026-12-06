"""Validate and route forward-only conditional Macro v2 steps."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from mobilerun.macro.action_spec import Action, State, action_name

BRANCH_ACTION = "if_else"
BranchChoice = Literal["then", "else"]


@dataclass(frozen=True)
class Branch:
    """Split consecutive steps into two alternatives followed by a shared step."""

    index: int
    else_index: int
    join_index: int

    def target(self, choice: BranchChoice) -> int:
        if choice == "else":
            return self.else_index
        return self.index + 1 if self.index + 1 < self.else_index else self.join_index


@dataclass(frozen=True)
class BranchPlan:
    branches: dict[int, Branch]
    join_after: dict[int, int]

    def successor(self, index: int) -> int:
        return self.join_after.get(index, index + 1)

    def recovery_indices(self, index: int, end: int) -> list[int]:
        """Expose only already selected steps, up to the next undecided branch."""
        path = []
        while index < end and index not in self.branches:
            path.append(index)
            index = self.successor(index)
        return path

    def validate_range(self, start: int, end: int) -> None:
        for branch in self.branches.values():
            if branch.index < start < branch.join_index or branch.index < end <= branch.join_index:
                raise ValueError("A partial replay cannot start or end inside a conditional branch")


def _validate_condition(condition: object) -> None:
    if not isinstance(condition, dict):
        raise ValueError("condition must be an object")
    package = condition.get("package")
    if not isinstance(package, str) or not package.strip():
        raise ValueError("condition.package is required")
    for field in ("page_anchor", "selector"):
        selector = condition.get(field)
        if (
            not isinstance(selector, dict)
            or len(selector) != 1
            or not selector.keys() <= {"resource_id", "text", "content_description"}
            or any(not isinstance(value, str) or not value.strip() for value in selector.values())
        ):
            raise ValueError(f"condition.{field} requires one exact resource_id, text, or content_description")


def compile_branches(actions: list[Action]) -> BranchPlan:
    """Resolve branch IDs and reject paths that could enter another branch body."""
    indices = [index for index, action in enumerate(actions) if action_name(action) == BRANCH_ACTION]
    if not indices:
        return BranchPlan({}, {})
    positions: dict[str, int] = {}
    for index, action in enumerate(actions):
        step_id = action.get("step_id") or f"idx_{index}"
        if not isinstance(step_id, str) or "{{" in step_id or step_id in positions:
            raise ValueError(f"step {index + 1}: a branched workflow requires unique, literal step IDs")
        positions[step_id] = index

    branches: dict[int, Branch] = {}
    join_after: dict[int, int] = {}
    previous_join = -1
    for index in indices:
        action = actions[index]
        try:
            if index < previous_join:
                raise ValueError("conditional branches cannot be nested or overlap")
            _validate_condition(action.get("condition"))
            if action.get("pre_state") or action.get("post_state"):
                raise ValueError("use condition.page_anchor and selector for a conditional step")
            else_id = action.get("else_step_id")
            join_id = action.get("join_step_id")
            if not isinstance(else_id, str) or not isinstance(join_id, str):
                raise ValueError("else_step_id and join_step_id must be step IDs")
            else_index = positions.get(else_id, -1)
            join_index = positions.get(join_id, -1)
            if not index < else_index <= join_index or join_index <= index + 1:
                raise ValueError("else and join must point forward, with at least one step in a branch")
        except ValueError as exc:
            raise ValueError(f"step {index + 1}: {exc}") from exc
        branches[index] = Branch(index, else_index, join_index)
        if index + 1 < else_index < join_index:
            join_after[else_index - 1] = join_index
        previous_join = join_index
    return BranchPlan(branches, join_after)


def evaluate_branch(condition: dict, state: State | None) -> tuple[BranchChoice | None, str]:
    """Choose a route from a fresh, attributable UI observation."""
    if not isinstance(state, dict):
        return None, "UI observation unavailable"
    nodes = state.get("nodes")
    phone = state.get("phone_state")
    if not isinstance(nodes, list) or not nodes or any(not isinstance(node, dict) for node in nodes):
        return None, "UI observation unavailable"
    if not isinstance(phone, dict) or phone.get("package") != condition["package"]:
        return None, "expected app context is missing or differs"

    def matching(selector: dict) -> int:
        return sum(all(node.get(key) == value for key, value in selector.items()) for node in nodes)

    if matching(condition["page_anchor"]) != 1:
        return None, "page anchor is missing or ambiguous"
    matches = matching(condition["selector"])
    if matches > 1:
        return None, "condition selector is ambiguous"
    return ("then", "selector found") if matches else ("else", "selector absent on the verified page")

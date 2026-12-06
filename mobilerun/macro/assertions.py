"""Generic 5-stage fail-closed UI assertion primitives for cross-app workflows.

The core evaluation function :func:`evaluate_scoped_assertion` is pure and
side-effect-free so the runtime executor and the Studio's zero-LLM rule
simulator share the exact same matching semantics.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

FAILURE_CODES = (
    "PASS",
    "OBSERVATION_UNAVAILABLE",
    "WRONG_PAGE",
    "NOT_FOUND",
    "AMBIGUOUS_TARGET",
    "VALUE_MISMATCH",
)


@dataclass(frozen=True)
class StageOutcome:
    stage: int
    name: str
    passed: bool
    detail: str


@dataclass(frozen=True)
class AssertionVerdict:
    passed: bool
    failure_code: str
    reason: str
    observed_value: Optional[str] = None
    matched_rule: Optional[str] = None
    page_anchors_matched: List[str] = field(default_factory=list)
    scope_match_count: int = 0
    matched_bounds: Optional[Dict[str, Any]] = None
    stages: List[StageOutcome] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["stages"] = [asdict(item) for item in self.stages]
        return data


def _node_text(node: Dict[str, Any]) -> str:
    return str(node.get("text") or "").strip()


def _node_desc(node: Dict[str, Any]) -> str:
    return str(node.get("content_description") or "").strip()


def _selector_matches(node: Dict[str, Any], selector: Dict[str, Any]) -> bool:
    if not selector:
        return False
    for key, expected in selector.items():
        if key == "text_contains":
            if str(expected) not in _node_text(node):
                return False
        elif key == "text":
            if _node_text(node) != str(expected).strip():
                return False
        elif key == "content_description":
            if _node_desc(node) != str(expected).strip():
                return False
        elif node.get(key) != expected:
            return False
    return True


def _bounds_edges(node: Dict[str, Any]) -> Optional[tuple[float, float, float]]:
    bounds = node.get("bounds")
    if not isinstance(bounds, dict):
        return None
    try:
        top = float(bounds["top"])
        bottom = float(bounds["bottom"])
    except (KeyError, TypeError, ValueError):
        return None
    center_y = bounds.get("center_y")
    try:
        cy = float(center_y) if center_y is not None else (top + bottom) / 2.0
    except (TypeError, ValueError):
        cy = (top + bottom) / 2.0
    return top, bottom, cy


def wildcard_text_matches(observed: str, candidate: str, *, mode: str = "exact") -> bool:
    """Match status/label text, allowing optional parenthetical content for ``(*)``."""
    norm_obs = observed.replace("（", "(").replace("）", ")").strip()
    norm_cand = candidate.replace("（", "(").replace("）", ")").strip()
    if "(*)" not in norm_cand:
        return (norm_cand in norm_obs) if mode == "contains" else (norm_cand == norm_obs)
    prefix, suffix = norm_cand.split("(*)", 1)
    pattern = re.escape(prefix) + r"(?:\([^()]+\))?" + re.escape(suffix)
    if mode == "contains":
        return re.search(pattern, norm_obs) is not None
    return re.fullmatch(pattern, norm_obs) is not None


def _normalize_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = [part.strip() for part in re.split(r"[|,]", value) if part.strip()]
        return parts
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()] if str(value).strip() else []


def _selector_label(selector: Dict[str, Any]) -> str:
    if not isinstance(selector, dict):
        return str(selector)
    parts = [f"{k}={v}" for k, v in selector.items() if v is not None]
    return ", ".join(parts) or "<empty>"


def _evaluate_rule(observed: str, action: Dict[str, Any]) -> tuple[bool, Optional[str], str]:
    op = str(action.get("expect_op") or "wildcard_in_set").strip().lower()
    expected_values = _normalize_list(
        action.get("expected_values")
        if action.get("expected_values") is not None
        else action.get("status_texts")
    )
    if not expected_values and op in {"wildcard_in_set", "in_set", "equals", "contains", "regex"}:
        return False, None, "assertion has no expected_values configured"

    if op == "wildcard_in_set":
        mode = str(action.get("match_mode") or "exact")
        for candidate in expected_values:
            if wildcard_text_matches(observed, candidate, mode=mode):
                return True, candidate, f"matched rule {candidate!r}"
        return False, None, f"observed {observed!r} not in {expected_values}"

    if op == "in_set":
        for candidate in expected_values:
            if observed.strip() == candidate:
                return True, candidate, f"matched {candidate!r}"
        return False, None, f"observed {observed!r} not in {expected_values}"

    if op == "equals":
        target = expected_values[0]
        if observed.strip() == target:
            return True, target, f"equals {target!r}"
        return False, None, f"observed {observed!r} != {target!r}"

    if op == "contains":
        for candidate in expected_values:
            if candidate in observed:
                return True, candidate, f"contains {candidate!r}"
        return False, None, f"observed {observed!r} does not contain any of {expected_values}"

    if op == "regex":
        pattern = expected_values[0]
        if re.search(pattern, observed):
            return True, pattern, f"matched regex /{pattern}/"
        return False, None, f"observed {observed!r} did not match /{pattern}/"

    if op == "number_range":
        cleaned = re.sub(r"[,_元¥$\s]", "", observed)
        match = re.search(r"[-+]?\d+(?:\.\d+)?", cleaned)
        if not match:
            return False, None, f"no numeric value in {observed!r}"
        num = float(match.group(0))
        min_v = action.get("min_value")
        max_v = action.get("max_value")
        if min_v is not None and num < float(min_v):
            return False, None, f"{num} < min_value {min_v}"
        if max_v is not None and num > float(max_v):
            return False, None, f"{num} > max_value {max_v}"
        return True, f"[{min_v}, {max_v}]", f"numeric value {num} within range"

    return False, None, f"unsupported expect_op: {op!r}"


def evaluate_scoped_assertion(
    action: Dict[str, Any], state: Optional[Dict[str, Any]]
) -> AssertionVerdict:
    """Run the deterministic 5-stage assertion pipeline on a single UI snapshot."""
    stages: List[StageOutcome] = []

    # Stage 1: Observation health
    nodes = (state or {}).get("nodes") if isinstance(state, dict) else None
    if not isinstance(state, dict) or not isinstance(nodes, list) or len(nodes) == 0:
        stages.append(
            StageOutcome(
                1, "观测通道健康检查", False, "UI 节点树为空或观测通道不可用 (OBSERVATION_UNAVAILABLE)"
            )
        )
        return AssertionVerdict(
            passed=False,
            failure_code="OBSERVATION_UNAVAILABLE",
            reason="UI observation snapshot is empty or unavailable",
            stages=stages,
        )
    stages.append(StageOutcome(1, "观测通道健康检查", True, f"实时控件树健康（共 {len(nodes)} 个节点）"))

    # Stage 2: Page identity & blocking overlay check
    phone = state.get("phone_state") or {}
    expected_pkg = action.get("page_package") or (
        ((action.get("pre_state") or {}).get("phone_state") or {}).get("package")
    )
    observed_pkg = phone.get("package") or phone.get("packageName")
    if expected_pkg and observed_pkg != expected_pkg:
        stages.append(
            StageOutcome(
                2,
                "页面锚点校验",
                False,
                f"当前应用包名不匹配：预期 {expected_pkg}，实际 {observed_pkg}",
            )
        )
        return AssertionVerdict(
            passed=False,
            failure_code="WRONG_PAGE",
            reason=f"wrong package: expected {expected_pkg!r}, observed {observed_pkg!r}",
            stages=stages,
        )

    blocked_by = action.get("blocked_by") or []
    for blocker in blocked_by:
        if isinstance(blocker, dict) and any(_selector_matches(n, blocker) for n in nodes):
            desc = _selector_label(blocker)
            stages.append(StageOutcome(2, "页面锚点校验", False, f"检测到遮挡浮层：{desc}"))
            return AssertionVerdict(
                passed=False,
                failure_code="WRONG_PAGE",
                reason=f"blocking overlay present: {desc}",
                stages=stages,
            )

    page_anchors = action.get("page_anchors") or []
    matched_anchors: List[str] = []
    for anchor in page_anchors:
        if not isinstance(anchor, dict) or not anchor:
            continue
        if any(_selector_matches(n, anchor) for n in nodes):
            matched_anchors.append(_selector_label(anchor))
        else:
            missing = _selector_label(anchor)
            stages.append(StageOutcome(2, "页面锚点校验", False, f"缺少页面锚点：{missing}"))
            return AssertionVerdict(
                passed=False,
                failure_code="WRONG_PAGE",
                reason=f"missing required page anchor: {missing}",
                page_anchors_matched=matched_anchors,
                stages=stages,
            )
    anchor_note = (
        f"匹配 {len(matched_anchors)} 个页面锚点"
        if matched_anchors
        else "包名校验通过（未声明额外锚点）"
    )
    stages.append(StageOutcome(2, "页面锚点校验", True, anchor_note))

    # Stage 3: Scoped target resolution & cardinality check
    scope = action.get("scope") or {}
    min_y: Optional[float] = None
    max_y: Optional[float] = None

    below_sel = scope.get("below")
    if isinstance(below_sel, dict) and below_sel:
        below_matches = [n for n in nodes if _selector_matches(n, below_sel)]
        if len(below_matches) != 1:
            stages.append(
                StageOutcome(
                    3,
                    "作用域与目标锁定",
                    False,
                    f"作用域上界 below 匹配 {len(below_matches)} 处（要求唯一）",
                )
            )
            return AssertionVerdict(
                passed=False,
                failure_code="WRONG_PAGE" if len(below_matches) == 0 else "AMBIGUOUS_TARGET",
                reason=f"scope.below matched {len(below_matches)} nodes",
                page_anchors_matched=matched_anchors,
                stages=stages,
            )
        edges = _bounds_edges(below_matches[0])
        if edges is not None:
            min_y = edges[1]

    above_sel = scope.get("above")
    if isinstance(above_sel, dict) and above_sel:
        above_matches = [n for n in nodes if _selector_matches(n, above_sel)]
        if len(above_matches) == 1:
            edges = _bounds_edges(above_matches[0])
            if edges is not None:
                max_y = edges[0]
        elif len(above_matches) > 1:
            stages.append(
                StageOutcome(
                    3,
                    "作用域与目标锁定",
                    False,
                    f"作用域下界 above 匹配 {len(above_matches)} 处（存在歧义）",
                )
            )
            return AssertionVerdict(
                passed=False,
                failure_code="AMBIGUOUS_TARGET",
                reason=f"scope.above matched {len(above_matches)} nodes",
                page_anchors_matched=matched_anchors,
                stages=stages,
            )
        elif not scope.get("allow_missing_above", False):
            stages.append(
                StageOutcome(3, "作用域与目标锁定", False, "未找到作用域下界 above 分隔栏")
            )
            return AssertionVerdict(
                passed=False,
                failure_code="WRONG_PAGE",
                reason="scope.above boundary not found",
                page_anchors_matched=matched_anchors,
                stages=stages,
            )

    exclude_selectors = [
        sel for sel in (scope.get("exclude") or []) if isinstance(sel, dict) and sel
    ]

    scoped_nodes: List[Dict[str, Any]] = []
    for node in nodes:
        if any(_selector_matches(node, sel) for sel in exclude_selectors):
            continue
        edges = _bounds_edges(node)
        if (min_y is not None or max_y is not None) and edges is None:
            continue
        if min_y is not None and edges is not None and edges[2] < min_y:
            continue
        if max_y is not None and edges is not None and edges[2] > max_y:
            continue
        scoped_nodes.append(node)

    key_text = str(action.get("target_key") or "").strip()
    item_selector = action.get("item_selector") or {}
    field_selector = action.get("field_selector") or {}
    cardinality = str(action.get("cardinality") or "unique").strip().lower()
    row_tolerance = float(action.get("row_tolerance_px", 140))

    target_rows: List[Dict[str, Any]] = []
    if key_text:
        key_mode = str(action.get("key_match_mode") or "contains")
        for node in scoped_nodes:
            if item_selector and not _selector_matches(node, item_selector):
                continue
            text = _node_text(node)
            if not text:
                continue
            matched = (text == key_text) if key_mode == "exact" else (key_text in text)
            if matched:
                target_rows.append(node)
    elif isinstance(item_selector, dict) and item_selector:
        target_rows = [n for n in scoped_nodes if _selector_matches(n, item_selector)]
    elif isinstance(field_selector, dict) and field_selector:
        target_rows = [n for n in scoped_nodes if _selector_matches(n, field_selector)]
    else:
        target_rows = [n for n in scoped_nodes if _node_text(n)]

    if not target_rows:
        stages.append(
            StageOutcome(3, "作用域与目标锁定", False, "限定作用域内未找到匹配目标 (NOT_FOUND)")
        )
        return AssertionVerdict(
            passed=False,
            failure_code="NOT_FOUND",
            reason="no matching target found within scoped bounds",
            page_anchors_matched=matched_anchors,
            scope_match_count=0,
            stages=stages,
        )

    if cardinality == "unique" and len(target_rows) > 1:
        stages.append(
            StageOutcome(
                3,
                "作用域与目标锁定",
                False,
                f"作用域内匹配到 {len(target_rows)} 条目标，违反唯一性要求 (AMBIGUOUS_TARGET)",
            )
        )
        return AssertionVerdict(
            passed=False,
            failure_code="AMBIGUOUS_TARGET",
            reason=f"expected unique target, matched {len(target_rows)} nodes",
            page_anchors_matched=matched_anchors,
            scope_match_count=len(target_rows),
            stages=stages,
        )

    def _row_sort_y(node: Dict[str, Any]) -> float:
        edges = _bounds_edges(node)
        return edges[2] if edges is not None else 0.0

    selected_row = min(target_rows, key=_row_sort_y)
    selected_edges = _bounds_edges(selected_row)
    stages.append(
        StageOutcome(
            3,
            "作用域与目标锁定",
            True,
            (
                "作用域内严格唯一命中 1 条目标"
                if len(target_rows) == 1
                else f"按 topmost 规则锁定顶部最新行（共 {len(target_rows)} 条）"
            ),
        )
    )

    # Stage 4: Extract field from selected row
    row_candidates: List[Dict[str, Any]] = []
    if isinstance(field_selector, dict) and field_selector:
        for node in scoped_nodes:
            if not _selector_matches(node, field_selector):
                continue
            if selected_edges is not None:
                edges = _bounds_edges(node)
                if edges is None or abs(edges[2] - selected_edges[2]) > row_tolerance:
                    continue
            row_candidates.append(node)
    elif key_text and selected_edges is not None:
        # Look for text nodes aligned in the same visual row as the matched key node
        row_candidates = [
            node
            for node in scoped_nodes
            if _node_text(node)
            and (_bounds_edges(node) is not None)
            and abs(_bounds_edges(node)[2] - selected_edges[2]) <= row_tolerance
        ]
    else:
        row_candidates = [selected_row]

    if not row_candidates:
        stages.append(StageOutcome(4, "目标行字段提取", False, "目标行内未找到指定字段 (NOT_FOUND)"))
        return AssertionVerdict(
            passed=False,
            failure_code="NOT_FOUND",
            reason="target row matched, but expected field was not found in row",
            page_anchors_matched=matched_anchors,
            scope_match_count=len(target_rows),
            matched_bounds=selected_row.get("bounds"),
            stages=stages,
        )

    if isinstance(field_selector, dict) and field_selector and len(row_candidates) > 1:
        stages.append(
            StageOutcome(
                4,
                "目标行字段提取",
                False,
                f"目标行内字段选择器匹配 {len(row_candidates)} 处 (AMBIGUOUS_TARGET)",
            )
        )
        return AssertionVerdict(
            passed=False,
            failure_code="AMBIGUOUS_TARGET",
            reason=f"field selector matched {len(row_candidates)} nodes in target row",
            page_anchors_matched=matched_anchors,
            scope_match_count=len(target_rows),
            matched_bounds=selected_row.get("bounds"),
            stages=stages,
        )

    # Stage 5: Rule evaluation
    if isinstance(field_selector, dict) and field_selector or len(row_candidates) == 1:
        field_node = row_candidates[0]
        observed_text = _node_text(field_node)
        stages.append(StageOutcome(4, "目标行字段提取", True, f"提取字段值：{observed_text!r}"))
        ok, matched_rule, detail = _evaluate_rule(observed_text, action)
        stages.append(StageOutcome(5, "确定性规则判定", ok, detail))
        return AssertionVerdict(
            passed=ok,
            failure_code="PASS" if ok else "VALUE_MISMATCH",
            reason=detail,
            observed_value=observed_text,
            matched_rule=matched_rule,
            page_anchors_matched=matched_anchors,
            scope_match_count=len(target_rows),
            matched_bounds=field_node.get("bounds") or selected_row.get("bounds"),
            stages=stages,
        )

    # Multiple sibling texts in the target row when no explicit field_selector was set:
    # check each distinct non-key text against the rule, reporting all observed texts on mismatch.
    row_texts = [_node_text(n) for n in row_candidates if _node_text(n)]
    stages.append(
        StageOutcome(4, "目标行字段提取", True, f"提取目标行文本：{', '.join(row_texts[:6])}")
    )
    for node in row_candidates:
        text = _node_text(node)
        ok, matched_rule, detail = _evaluate_rule(text, action)
        if ok:
            stages.append(StageOutcome(5, "确定性规则判定", True, detail))
            return AssertionVerdict(
                passed=True,
                failure_code="PASS",
                reason=detail,
                observed_value=text,
                matched_rule=matched_rule,
                page_anchors_matched=matched_anchors,
                scope_match_count=len(target_rows),
                matched_bounds=node.get("bounds") or selected_row.get("bounds"),
                stages=stages,
            )

    non_key_texts = [t for t in row_texts if t != key_text] or row_texts
    observed_summary = " | ".join(dict.fromkeys(non_key_texts))
    _, _, detail = _evaluate_rule(observed_summary, action)
    stages.append(StageOutcome(5, "确定性规则判定", False, detail))
    return AssertionVerdict(
        passed=False,
        failure_code="VALUE_MISMATCH",
        reason=detail,
        observed_value=observed_summary,
        page_anchors_matched=matched_anchors,
        scope_match_count=len(target_rows),
        matched_bounds=selected_row.get("bounds"),
        stages=stages,
    )


async def assert_scoped_field(player, driver, action: Dict[str, Any], current_state):
    """Execute a read-only 5-stage scoped assertion with bounded polling & refresh."""
    timeout_s = min(60.0, max(0.0, float(action.get("timeout_s", 0.0))))
    poll_s = max(0.05, float(action.get("poll_s", 0.5)))
    max_refreshes = min(3, max(0, int(action.get("max_refreshes", 0))))
    refresh_selector = action.get("refresh_selector") or {}
    refresh_settle_s = max(0.0, float(action.get("refresh_settle_s", 2.0)))
    degraded_limit = max(1, int(action.get("degraded_polls", 3)))

    deadline = time.monotonic() + timeout_s
    refreshes = 0
    polls = 0
    empty_streak = 0
    state = current_state if current_state else await player.get_current_state_snapshot()

    while True:
        verdict = evaluate_scoped_assertion(action, state)
        if verdict.passed:
            break

        if verdict.failure_code == "OBSERVATION_UNAVAILABLE":
            empty_streak += 1
            if empty_streak >= degraded_limit:
                break
        else:
            empty_streak = 0

        # Ambiguity is structural; waiting won't resolve duplicate rows unless refreshed.
        player.journal.append(
            "scoped_assertion_poll",
            label=action.get("label") or action.get("intent") or "scoped assertion",
            poll=polls,
            refreshes=refreshes,
            failure_code=verdict.failure_code,
            observed_value=verdict.observed_value,
        )

        # Optional bounded read-only refresh button click (only when uniquely visible)
        if refreshes < max_refreshes and isinstance(refresh_selector, dict) and refresh_selector:
            refresh_nodes = [
                n for n in (state or {}).get("nodes", []) if _selector_matches(n, refresh_selector)
            ]
            if len(refresh_nodes) == 1:
                bounds = refresh_nodes[0].get("bounds") or {}
                cx, cy = bounds.get("center_x"), bounds.get("center_y")
                if cx is not None and cy is not None:
                    if await driver.tap(int(cx), int(cy)) is False:
                        break
                    refreshes += 1
                    await asyncio.sleep(refresh_settle_s)
                    polls += 1
                    state = await player.get_current_state_snapshot()
                    continue

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(min(poll_s, remaining))
        polls += 1
        state = await player.get_current_state_snapshot()

    player._last_assertion_verdict = verdict
    player.journal.append(
        "scoped_assertion",
        label=action.get("label") or action.get("intent") or "scoped assertion",
        verdict="PASS" if verdict.passed else "FAILED",
        failure_code=verdict.failure_code,
        reason=verdict.reason,
        observed_value=verdict.observed_value,
        matched_rule=verdict.matched_rule,
        expected_values=_normalize_list(action.get("expected_values")),
        page_anchors_matched=verdict.page_anchors_matched,
        scope_match_count=verdict.scope_match_count,
        matched_bounds=verdict.matched_bounds,
        refreshes=refreshes,
        polls=polls,
    )
    if verdict.passed:
        logger.info(
            "✅ assert_scoped_field passed (%s): %s",
            action.get("label") or "check",
            verdict.observed_value,
        )
    else:
        logger.error(
            "❌ assert_scoped_field failed [%s]: %s",
            verdict.failure_code,
            verdict.reason,
        )
    return verdict.passed

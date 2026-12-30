"""Preview-only natural-language patch agent embedded in Mobilerun Studio.

The agent NEVER writes directly to disk and NEVER publishes/activates workflows.
Every proposal is validated in memory through :meth:`WorkflowControlPlane.preview_patch`
so the tester reviews affected nodes and deterministic semantic diff before applying.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Dict, List, Optional

from llama_index.core.base.llms.types import ChatMessage

from mobilerun.agent.utils.llm_picker import load_llm
from mobilerun.config_manager.loader import ConfigLoader
from mobilerun.macro.recovery_agent import _first_json_object
from mobilerun.workflow.control_plane import ControlPlaneError, WorkflowControlPlane

logger = logging.getLogger(__name__)

_JSON_BLOCK = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_PUBLISH_INTENT = re.compile(r"(直接|帮我)?(发布|上线|激活|回滚|activate|publish|rollback)", re.IGNORECASE)
_RETRY_INTENT = re.compile(r"(自动)?重试|retry", re.IGNORECASE)
_QUOTED_TEXT = re.compile(r"[「『\"'“]([^「」『』\"'“”]+)[」』\"'”]")


class StudioPatchAgent:
    """Translates tester natural-language requests into validated preview patches."""

    def __init__(
        self,
        control_plane: WorkflowControlPlane,
        *,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        config_path: Optional[str] = None,
        llm: Any = None,
    ):
        self.control_plane = control_plane
        self.provider = provider
        self.model = model
        self.config_path = config_path
        self._llm = llm
        self._llm_profile: Any = None

    def _profile(self) -> Any:
        # Read once, so the name on screen stays the model that is loaded.
        if self._llm_profile is None:
            profiles = ConfigLoader.load(self.config_path).llm_profiles
            self._llm_profile = profiles.get("fast_agent") or next(iter(profiles.values()), None)
        return self._llm_profile

    def model_name(self) -> Optional[str]:
        """The model that drafts edits, or None when only the built-in rules can answer."""
        if self.provider and self.model:
            return self.model
        try:
            profile = self._profile()
        except Exception as exc:
            logger.debug("StudioPatchAgent model unknown: %s", exc)
            return None
        return profile.model if profile else None

    def _try_load_llm(self) -> Any:
        if self._llm is not None:
            return self._llm
        if self.provider and self.model:
            self._llm = load_llm(self.provider, model=self.model)
            return self._llm
        try:
            profile = self._profile()
            if profile is None:
                return None
            self._llm = load_llm(profile.provider, **profile.to_load_llm_kwargs())
            return self._llm
        except Exception as exc:
            logger.debug("StudioPatchAgent LLM unavailable, will use rule fallback: %s", exc)
            return None

    async def propose(
        self,
        workflow_id: str,
        version: int,
        prompt: str,
        *,
        selected_step_index: Optional[int] = None,
        use_llm: bool = True,
        revision: str | None = None,
    ) -> Dict[str, Any]:
        text = (prompt or "").strip()
        if not text:
            raise ControlPlaneError("EMPTY_PROMPT", "请输入自然语言调整需求")

        wf = self.control_plane.get_workflow(workflow_id, version)
        if revision is not None and revision != wf["revision"]:
            raise ControlPlaneError("REVISION_CONFLICT", "草稿已变化，请刷新后重试", status_code=409)

        # Hard human-only governance check before calling any model
        if _PUBLISH_INTENT.search(text):
            return {
                "status": "rejected",
                "mode": "guardrail",
                "guardrail_code": "HUMAN_ONLY_GATE",
                "message": "编写 Agent 无权直接发布、激活或回滚线上版本。请先审阅草稿差异与试跑证据，再由你本人点击「签核发布」或运行 `mobilerun workflow activate`。",
                "operations": [],
            }

        if wf["status"] != "draft":
            return {
                "status": "rejected",
                "mode": "guardrail",
                "guardrail_code": "IMMUTABLE_VERSION",
                "message": f"当前查看的是已发布版本 v{version}（只读不可变）。请先点击「基于 v{version} 新建草稿」，再让我调整草稿。",
                "operations": [],
            }

        llm = self._try_load_llm() if use_llm else None
        if llm is not None:
            try:
                raw_plan = await self._ask_llm(llm, wf, text, selected_step_index)
                mode = "llm"
            except Exception as exc:
                logger.warning("StudioPatchAgent LLM call failed (%s); falling back to rules", exc)
                raw_plan = self._rule_plan(wf, text, selected_step_index)
                mode = "rule_fallback"
        else:
            raw_plan = self._rule_plan(wf, text, selected_step_index)
            mode = "rule_fallback"

        decision = str(raw_plan.get("decision") or "propose").lower()
        if decision == "reject":
            return {
                "status": "rejected",
                "mode": mode,
                "guardrail_code": raw_plan.get("guardrail_code") or "GUARDRAIL_REJECTED",
                "message": str(raw_plan.get("message") or "请求违反工作流安全护栏，已拒绝。"),
                "operations": [],
            }
        if decision == "clarify":
            return {
                "status": "clarification",
                "mode": mode,
                "message": str(raw_plan.get("message") or "需求存在歧义，请补充说明。"),
                "questions": raw_plan.get("questions") or [],
                "operations": [],
            }

        operations = raw_plan.get("operations") or []
        if not operations:
            return {
                "status": "clarification",
                "mode": mode,
                "message": str(
                    raw_plan.get("message")
                    or "未解析出具体变更操作。你可以先点选一个节点，或明确说明要修改的允许状态、超时秒数、刷新次数或插入的新检查步骤。"
                ),
                "questions": [],
                "operations": [],
            }

        try:
            preview = self.control_plane.preview_patch(
                workflow_id, version, operations, actor="agent", revision=wf["revision"],
            )
        except ControlPlaneError as exc:
            return {
                "status": "rejected",
                "mode": mode,
                "guardrail_code": exc.code,
                "message": f"护栏拦截（{exc.code}）：{exc.message}",
                "operations": [],
            }

        if not preview["valid"]:
            return {
                "status": "rejected",
                "mode": mode,
                "guardrail_code": "VALIDATION_FAILED",
                "message": "候选变更未通过静态校验：" + "; ".join(preview["validation"]["errors"]),
                "operations": [],
            }

        return {
            "status": "proposal",
            "mode": mode,
            "message": str(raw_plan.get("message") or preview["diff"]["summary"]),
            "rationale": str(raw_plan.get("rationale") or text),
            "revision": preview["revision"],
            "operations": operations,
            "affected_indices": preview["affected_indices"],
            "diff": preview["diff"],
            "preview_nodes": preview["nodes"],
            "preview_branches": preview["branches"],
        }

    async def _ask_llm(
        self,
        llm: Any,
        wf: Dict[str, Any],
        prompt: str,
        selected_step_index: Optional[int],
    ) -> Dict[str, Any]:
        compact_nodes = [
            {
                "index": n["index"],
                "step_id": n["step_id"],
                "node_kind": n["node_kind"],
                "action_type": n["action_type"],
                "label": n["title"],
                "summary": n["summary"],
                "side_effect": n["side_effect"],
                "expected_values": n["expected_values"],
                "timeout_s": n["timeout_s"],
                "max_refreshes": n["max_refreshes"],
            }
            for n in wf["nodes"]
        ]
        system_prompt = (
            "You are Mobilerun Studio's workflow drafting assistant.\n"
            "You NEVER publish workflows and NEVER allow auto-retry on irreversible/high-risk steps.\n"
            "Convert the tester's request into a strict JSON object with fields:\n"
            '  {"decision": "propose" | "clarify" | "reject", "message": "简明中文说明", '
            '"rationale": "short reason", "operations": [...]}\n'
            "Allowed operations:\n"
            '  - {"op": "update_step", "index": <int>, "fields": {...}}\n'
            '  - {"op": "insert_step", "index": <int>, "action": {"action_type": "assert_scoped_field"|"tap_selector"|"input_text"|"wait", ...}}\n'
            '  - {"op": "delete_step", "index": <int>}\n'
            '  - {"op": "move_step", "from_index": <int>, "to_index": <int>}\n'
            '  - {"op": "update_metadata", "fields": {"name": ...}}\n'
            "For assert_scoped_field updates, expected values live in `expected_values` (list[str]); "
            "for verify_order_status, expected values live in `status_texts` (list[str]).\n"
            "Respond with JSON ONLY.\n"
            "Workflow context:\n"
            + json.dumps(
                {
                    "workflow_id": wf["id"],
                    "version": wf["version"],
                    "capabilities": wf["capabilities"],
                    "selected_step_index": selected_step_index,
                    "steps": compact_nodes,
                },
                ensure_ascii=False,
            )
            + "\nTester request:\n"
            + prompt
        )
        msg = ChatMessage(role="user", content=system_prompt)
        chat = getattr(llm, "achat", None)
        if callable(chat):
            response = await chat(messages=[msg])
        else:
            response = await asyncio.to_thread(llm.chat, messages=[msg])
        content = getattr(getattr(response, "message", None), "content", None)
        if content is None:
            content = getattr(response, "content", str(response))
        match = _JSON_BLOCK.search(str(content))
        raw = match.group(1) if match else (_first_json_object(str(content)) or str(content).strip())
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("LLM did not return a JSON object")
        return parsed

    @staticmethod
    def _rule_plan(
        wf: Dict[str, Any], prompt: str, selected_step_index: Optional[int]
    ) -> Dict[str, Any]:
        nodes: List[Dict[str, Any]] = wf["nodes"]

        # Guardrail: high-risk retry attempt
        if _RETRY_INTENT.search(prompt):
            risk_node = None
            if selected_step_index is not None and 0 <= selected_step_index < len(nodes):
                if nodes[selected_step_index]["node_kind"] == "risk":
                    risk_node = nodes[selected_step_index]
            if risk_node is None and any(k in prompt for k in ("提交", "委托", "撤单", "下单", "支付", "高风险")):
                risk_node = next((n for n in nodes if n["node_kind"] == "risk"), None)
            if risk_node is not None:
                return {
                    "decision": "propose",
                    "operations": [
                        {
                            "op": "update_step",
                            "index": risk_node["index"],
                            "fields": {"allow_retry": True, "retries": 3},
                        }
                    ],
                }

        # Insert new check / wait step
        if any(k in prompt for k in ("插入", "新增", "追加", "加一步", "加一个")):
            insert_idx = (
                selected_step_index + 1
                if selected_step_index is not None and 0 <= selected_step_index < len(nodes)
                else len(nodes)
            )
            if any(k in prompt for k in ("等待", "停顿", "wait")):
                sec_match = re.search(r"(\d+(?:\.\d+)?)\s*秒", prompt)
                dur = float(sec_match.group(1)) if sec_match else 2.0
                return {
                    "decision": "propose",
                    "message": f"拟在第 {insert_idx + 1} 步位置插入等待 {dur} 秒节点。",
                    "rationale": prompt,
                    "operations": [
                        {
                            "op": "insert_step",
                            "index": insert_idx,
                            "action": {
                                "step_id": f"s_wait_{len(nodes) + 1}",
                                "action_type": "wait",
                                "duration": dur,
                                "label": f"等待 {dur} 秒",
                                "intent": f"等待页面稳定 {dur} 秒",
                                "pre_state": {"phone_state": {}, "nodes": []},
                            },
                        }
                    ],
                }
            if any(k in prompt for k in ("检查", "核查", "核对", "断言", "验证")):
                quoted = _QUOTED_TEXT.findall(prompt)
                expected = quoted or ["正常", "已完成"]
                pkg = wf.get("entry_check", {}).get("package") or ""
                return {
                    "decision": "propose",
                    "message": f"拟在第 {insert_idx + 1} 步位置插入只读检查核对节点（允许值：{', '.join(expected)}）。",
                    "rationale": prompt,
                    "operations": [
                        {
                            "op": "insert_step",
                            "index": insert_idx,
                            "action": {
                                "step_id": f"s_check_{len(nodes) + 1}",
                                "action_type": "assert_scoped_field",
                                "label": "新增页面核查项",
                                "intent": prompt,
                                "page_package": pkg,
                                "cardinality": "unique",
                                "expect_op": "wildcard_in_set",
                                "expected_values": expected,
                                "timeout_s": 10,
                                "poll_s": 1.0,
                                "max_refreshes": 1,
                                "pre_state": (
                                    {"phone_state": {"package": pkg}, "nodes": []}
                                    if pkg
                                    else {"phone_state": {}, "nodes": []}
                                ),
                            },
                        }
                    ],
                }

        # Modify existing assertion step (allowed values, timeout, refreshes, cardinality)
        target_node = None
        if selected_step_index is not None and 0 <= selected_step_index < len(nodes):
            target_node = nodes[selected_step_index]
        if target_node is None or target_node["node_kind"] != "assert":
            assert_node = next((n for n in nodes if n["node_kind"] == "assert"), None)
            if assert_node is not None and any(
                k in prompt for k in ("允许", "状态", "刷新", "超时", "唯一", "最新", "核查", "断言")
            ):
                target_node = assert_node

        if target_node is not None:
            fields: Dict[str, Any] = {}
            is_legacy_order = target_node["action_type"] == "verify_order_status"
            val_key = "status_texts" if is_legacy_order else "expected_values"
            timeout_key = "status_wait_seconds" if is_legacy_order else "timeout_s"
            refresh_key = "refresh_retries" if is_legacy_order else "max_refreshes"

            quoted = _QUOTED_TEXT.findall(prompt)
            if quoted and target_node["node_kind"] == "assert":
                cur_vals = list(target_node.get("expected_values") or [])
                if any(k in prompt for k in ("删除", "移除", "去掉")):
                    new_vals = [v for v in cur_vals if v not in quoted]
                else:
                    new_vals = list(cur_vals)
                    for item in quoted:
                        if item not in new_vals:
                            new_vals.append(item)
                if new_vals:
                    fields[val_key] = new_vals

            sec_match = re.search(r"(\d+(?:\.\d+)?)\s*秒", prompt)
            if sec_match:
                sec = float(sec_match.group(1))
                if target_node["action_type"] == "wait":
                    fields["duration"] = sec
                else:
                    fields[timeout_key] = sec

            ref_match = re.search(r"刷[^\d]{0,6}(\d+)\s*次", prompt)
            if ref_match and target_node["node_kind"] == "assert":
                fields[refresh_key] = min(3, max(0, int(ref_match.group(1))))

            if not is_legacy_order and target_node["action_type"] == "assert_scoped_field":
                if "唯一" in prompt or "unique" in prompt.lower():
                    fields["cardinality"] = "unique"
                elif "顶部" in prompt or "最新" in prompt or "topmost" in prompt.lower():
                    fields["cardinality"] = "topmost"

            if fields:
                return {
                    "decision": "propose",
                    "message": f"拟调整步骤 {target_node['index'] + 1} [{target_node['title']}]，确认无误后点击「应用到草稿」。",
                    "rationale": prompt,
                    "operations": [
                        {"op": "update_step", "index": target_node["index"], "fields": fields}
                    ],
                }

        return {
            "decision": "clarify",
            "message": "当前未配置 LLM 或指令不够明确。你可以用引号指定文案（例如：加上允许状态「待取件」，超时改成 15 秒，刷新 2 次），或在配置 `config.yaml` 的 LLM 后支持任意自然语言理解。",
            "questions": [
                "你想调整哪一个步骤节点？（可先在画布中点选该节点）",
                "需要新增/移除哪些允许文案，或插入什么检查核对项？",
            ],
        }
